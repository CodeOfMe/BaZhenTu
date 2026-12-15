"""八阵图 (BaZhenTu):批量管理主机资源、向多台机器分发命令与任务。

零第三方依赖,默认走系统 ssh/sshpass;安装 paramiko 后可获得更可靠的
密码登录与主机密钥校验支持。
"""

try:
    # 版本号唯一来源是包元数据(pyproject.toml),避免两处硬编码失步
    from importlib.metadata import version as _pkg_version

    __version__ = _pkg_version("bazhentu")
except Exception:  # 源码树未安装时的兜底
    __version__ = "0.0.0.dev0"