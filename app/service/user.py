"""用户资料和登录状态存储于 Redis，资料维护与登录 TTL 独立。"""

from datetime import datetime
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, StringConstraints, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.config.user import UserCacheSettings
from app.infrastructure.redis_user import RedisUserStore, UserStorageUnavailableError


PlatformCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")]
EmploymentStatus = Literal["employed", "resigned"]


def reject_duplicate_departments(values: list[str]) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError("部门名称不能重复。")
    return values


DepartmentName = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1),
    Field(description="一个部门名称，去除首尾空白后必须非空；当前不解释部门 ID 或层级。"),
]
Departments = Annotated[
    list[DepartmentName], Field(strict=True, json_schema_extra={"uniqueItems": True}),
    AfterValidator(reject_duplicate_departments),
]
PortraitEntry = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1),
    Field(description="单条主用户画像正文，必须为字符串，去除首尾空白后至少包含 1 个字符。"),
]
PortraitEntries = Annotated[list[PortraitEntry], Field(strict=True)]


class UserKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    userid: str = Field(min_length=1, description="用户全局唯一字符串标识，作为哈希表键。")

    @field_validator("userid")
    @classmethod
    def reject_blank_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("用户标识不能仅包含空白字符。")
        return value


class UserToken(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    access_token: str = Field(min_length=1, repr=False, description="用户成功登录后获得的访问令牌，与请求头用于平台认证的 Bearer 令牌不同；不可为空或纯空白。")

    @field_validator("access_token")
    @classmethod
    def reject_blank_token(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("用户访问令牌不能仅包含空白字符。")
        return value


class UserLoginRequest(UserKey, UserToken):
    """可信平台同步用户登录事件，必须绑定用户与其令牌。"""


class UserTokenConflictError(Exception):
    """有效 token 已绑定其他用户，禁止改变其身份。"""


class UserInfo(UserKey):
    username: str = Field(min_length=1, description="用户展示名称。")
    permissions: dict[PlatformCode, StrictInt] = Field(description="平台权限映射，键为已配置的 platform_code，值为整数等级；空对象撤销全部权限。")
    departments: Departments = Field(default_factory=list, description="用户所属的部门名称列表，名称去除首尾空白后不得为空或重复；无部门、旧资料或完整资料中省略时为 []，不接受 null；列表顺序不表示主部门或权限。")
    employment_status: EmploymentStatus = Field(default="employed", description="用户任职状态：employed 在职，resigned 离职；完整资料中省略或旧资料缺字段时为 employed，不接受 null。仅为资料标识，不影响登录、文件权限或管理员身份。")

    @field_validator("username")
    @classmethod
    def reject_blank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("用户名不能仅包含空白字符。")
        return value


class UserNotFoundError(Exception):
    """用户资料尚未同步，不能创建登录缓存。"""


class UserFilePermission(BaseModel):
    file_level: int | None = Field(strict=True, ge=0, description="用户在认证调用平台的文件访问等级，严格非负整数，显式 0 有效；用户未登记或无本平台权限键时为 null，不返回其他平台映射。")


class UserPortrait(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    preference: PortraitEntries = Field(default_factory=list, description="用户偏好区记录正文列表，允许为空数组或同分区重复文案。")
    work_scope: PortraitEntries = Field(default_factory=list, description="用户主要工作范围区记录正文列表，允许为空数组或同分区重复文案。")
    recent_work: PortraitEntries = Field(default_factory=list, description="用户近期工作区记录正文列表，允许为空数组或同分区重复文案。")
    updated_at: datetime = Field(description="画像同步生成时间戳（ISO-8601），必须包含时区信息。")

    @field_validator("updated_at", mode="before")
    @classmethod
    def reject_numeric_timestamp(cls, value):
        # 拒绝整数或浮点时间戳被隐式转换为 UTC datetime，强制要求明确带时区的 ISO-8601 时间字符串或 datetime 对象。
        if isinstance(value, (int, float, bool)):
            raise ValueError("画像同步时间必须为带时区的 ISO-8601 时间字符串，不能为数字或布尔值。")
        return value

    @field_validator("updated_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("画像同步时间必须包含时区信息。")
        return value


class UserPortraitSyncItem(UserPortrait):
    userid: str = Field(strict=True, min_length=1, max_length=128, description="主用户全局唯一字符串标识，1 到 128 个字符，非空且不全为空白。")

    @field_validator("userid")
    @classmethod
    def reject_blank_userid(cls, value: str) -> str:
        # 保持与 UserKey 及 Redis Hash field 精确一致，仅校验非纯空白，不自动裁剪首尾字符。
        if not value.strip():
            raise ValueError("用户标识不能仅包含空白字符。")
        return value


class UserBasicInfo(UserKey):
    username: str = Field(min_length=1, description="用户展示名称。")
    departments: Departments = Field(default_factory=list, description="用户所属的部门名称列表；无部门或旧资料缺少该字段时为 []，不表示文件权限或管理员身份。")
    employment_status: EmploymentStatus = Field(default="employed", description="用户任职状态：employed 在职，resigned 离职；旧资料缺少该字段时为 employed。不改变登录有效性或权限。")
    portrait: UserPortrait | None = Field(default=None, description="主用户三分区画像（preference、work_scope、recent_work、updated_at）；用户尚无画像记录时为 null。")


class UserInfoPatch(UserKey):
    username: str | None = Field(default=None, min_length=1, description="需要更新的用户名；省略保留原值，不接受 null 或纯空白。新增用户必须提供。")
    permissions: dict[PlatformCode, StrictInt] | None = Field(default=None, description="需要整体替换的平台权限；省略保留原值，空对象撤销全部权限，不接受 null。新增用户必须提供。")
    # None 仅作为省略标记，显式 null 会由下方校验拒绝，OpenAPI 不声明 null 输入。
    departments: Departments | SkipJsonSchema[None] = Field(
        default=None, json_schema_extra=lambda schema: schema.pop('default', None),
        description="整体替换的部门名称列表；已有用户省略则保留，[] 清空，不接受 null；名称去除首尾空白后不得为空或重复，新增用户省略时为 []。",
    )
    employment_status: EmploymentStatus | SkipJsonSchema[None] = Field(
        default=None, json_schema_extra=lambda schema: schema.pop('default', None),
        description="需要更新的任职状态：employed 在职，resigned 离职；已有用户省略则保留，新增用户省略时为 employed，不接受 null。仅记录资料，不禁用登录或文件访问。",
    )

    @model_validator(mode="after")
    def validate_patch(self):
        fields = self.model_fields_set - {"userid"}
        if not fields:
            raise ValueError("至少提供 username、permissions、departments 或 employment_status 中的一项。")
        if any(getattr(self, name) is None for name in fields):
            raise ValueError("用户更新字段不能为 null。")
        if self.username is not None and not self.username.strip():
            raise ValueError("用户名不能仅包含空白字符。")
        return self


@dataclass(frozen=True)
class UserProfile:
    userid: str
    username: str
    permissions: Mapping[str, int]
    departments: tuple[str, ...] = ()
    employment_status: EmploymentStatus = "employed"


@dataclass(frozen=True)
class UserSnapshot:
    userid: str
    username: str
    permissions: Mapping[str, int]
    is_logged_in: bool
    ttl: int
    departments: tuple[str, ...] = ()
    employment_status: EmploymentStatus = "employed"


@dataclass(frozen=True)
class UserLoginStatus:
    userid: str | None
    is_logged_in: bool
    ttl: int
    username: str | None = None
    departments: tuple[str, ...] | None = None
    employment_status: EmploymentStatus | None = None


class UserService:
    def __init__(self, platform_codes: Iterable[str], settings: UserCacheSettings, store: RedisUserStore):
        self._platform_codes = frozenset(platform_codes)
        self._settings = settings
        self._store = store

    def validate_updates(self, users: list[UserInfo]) -> None:
        seen = set()
        for user in users:
            if user.userid in seen:
                raise ValueError("同一批用户更新不能包含重复 userid。")
            seen.add(user.userid)
            if user.permissions.keys() - self._platform_codes:
                raise ValueError("用户权限包含未配置的平台代号。")

    def validate_portraits(self, portraits: list[UserPortraitSyncItem]) -> None:
        seen = set()
        for item in portraits:
            if item.userid in seen:
                raise ValueError("同一批用户画像更新不能包含重复 userid。")
            seen.add(item.userid)

    @staticmethod
    def _encode_portrait(portrait: UserPortrait) -> str:
        # 仅持久化三分区列表与更新时间，避免在 value 中冗余写入 userid。
        return UserPortrait(
            preference=portrait.preference,
            work_scope=portrait.work_scope,
            recent_work=portrait.recent_work,
            updated_at=portrait.updated_at,
        ).model_dump_json()

    @staticmethod
    def _decode_portrait(raw: str) -> UserPortrait:
        try:
            return UserPortrait.model_validate_json(raw)
        except ValueError:
            raise UserStorageUnavailableError() from None

    @staticmethod
    def _encode(user: UserInfo) -> str:
        # 用户资料与登录键分开，资料 JSON 不包含登录状态或有效期。
        return UserInfo(userid=user.userid, username=user.username, permissions=user.permissions,
                        departments=user.departments, employment_status=user.employment_status).model_dump_json()

    @staticmethod
    def _decode(raw: str) -> UserProfile:
        try:
            info = UserInfo.model_validate_json(raw)
        except ValueError:
            raise UserStorageUnavailableError() from None
        return UserProfile(info.userid, info.username, MappingProxyType(dict(info.permissions)),
                           tuple(info.departments), info.employment_status)

    async def replace_all(self, users: list[UserInfo]) -> int:
        self.validate_updates(users)
        return await self._store.replace_all({user.userid: self._encode(user) for user in users})

    async def replace_all_portraits(self, portraits: list[UserPortraitSyncItem]) -> int:
        self.validate_portraits(portraits)
        return await self._store.replace_all_portraits({item.userid: self._encode_portrait(item) for item in portraits})

    async def update_info(self, update: UserInfoPatch) -> UserProfile:
        # 以原始资料比较并交换，防止两个并发的部分字段更新相互覆盖。
        if update.permissions is not None and update.permissions.keys() - self._platform_codes:
            raise ValueError("用户权限包含未配置的平台代号。")
        for _ in range(8):
            raw = await self._store.get_info(update.userid)
            old = self._decode(raw) if raw is not None else None
            if old is None and (update.username is None or update.permissions is None):
                raise ValueError("新增用户必须同时提供 username 和 permissions。")
            info = UserInfo(
                userid=update.userid,
                username=update.username if update.username is not None else old.username,
                permissions=update.permissions if update.permissions is not None else dict(old.permissions),
                # 增量省略保留旧部门；新增或旧 JSON 未提供时使用空列表，不改变旧调用的建档要求。
                departments=(update.departments if update.departments is not None
                             else list(old.departments) if old is not None else []),
                # 任职状态随资料保存；增量省略保留，旧资料和新增用户兼容为在职，不触碰登录键。
                employment_status=(update.employment_status if update.employment_status is not None
                                   else old.employment_status if old is not None else "employed"),
            )
            self.validate_updates([info])
            encoded = self._encode(info)
            if await self._store.compare_update(update.userid, raw, encoded):
                return self._decode(encoded)
        raise UserStorageUnavailableError()

    async def get_info(self, userid: str) -> UserProfile | None:
        raw = await self._store.get_info(userid)
        return self._decode(raw) if raw is not None else None

    async def get_basic_info(self, userid: str) -> UserBasicInfo | None:
        userid = UserKey(userid=userid).userid
        profile_raw, portrait_raw = await self._store.get_info_with_portrait(userid)
        if profile_raw is None:
            return None
        profile = self._decode(profile_raw)
        if profile.userid != userid:
            # 权威资料的索引和正文身份不一致时拒绝返回，避免错用另一用户资料。
            raise UserStorageUnavailableError()
        portrait = self._decode_portrait(portrait_raw) if portrait_raw is not None else None
        return UserBasicInfo(
            userid=profile.userid,
            username=profile.username,
            departments=list(profile.departments),
            employment_status=profile.employment_status,
            portrait=portrait,
        )

    async def get_file_permission(self, userid: str, platform_code: str) -> UserFilePermission:
        userid = UserKey(userid=userid).userid
        profile = await self.get_info(userid)
        if profile is not None and profile.userid != userid:
            # 权威资料的索引和正文身份不一致时不能借用另一用户的等级放行。
            raise UserStorageUnavailableError()
        if profile is None or platform_code not in profile.permissions:
            return UserFilePermission(file_level=None)
        level = profile.permissions[platform_code]
        # 旧权限维护接口允许有符号整数；文件读取接口只接受非负等级，异常值一律拒绝放行。
        # 用显式键存在性区分未授权和等级 0，不读取或续期任何用户登录键。
        if type(level) is not int or level < 0:
            raise UserStorageUnavailableError()
        return UserFilePermission(file_level=level)

    async def create_login(self, userid: str, access_token: str) -> UserLoginStatus:
        login = UserLoginRequest(userid=userid, access_token=access_token)
        ttl = await self._store.create_login(login.userid, login.access_token, self._settings.ttl_seconds)
        if ttl == -1:
            raise UserTokenConflictError()
        if not ttl:
            raise UserNotFoundError()
        return UserLoginStatus(userid, True, ttl)

    async def get(self, userid: str) -> UserSnapshot | None:
        result = await self._store.get_login(userid)
        if result is None:
            return None
        raw, ttl_ms = result
        profile = self._decode(raw)
        return UserSnapshot(profile.userid, profile.username, profile.permissions,
                            True, max(1, math.ceil(ttl_ms / 1000)), profile.departments,
                            profile.employment_status)

    async def is_login_valid(self, userid: str) -> bool:
        return await self.get(userid) is not None

    async def touch_login(self, access_token: str) -> UserLoginStatus:
        token = UserToken(access_token=access_token).access_token
        result = await self._store.touch_login(token, self._settings.ttl_seconds)
        if result is None:
            return UserLoginStatus(None, False, 0)
        # 资料与续期在同一次 Redis 脚本中读取，避免随后查询姓名时用户已被移除。
        profile = self._decode(result[2])
        return UserLoginStatus(result[0], True, result[1], profile.username, profile.departments,
                               profile.employment_status)
