import logging
import re

import pytest

logger = logging.getLogger(__name__)

# pods日志备份配置
pods_log_dir = "/var/log/pods"      # 待备份的pods日志目录(各节点本地)
pods_log_bak_base_dir = "/ko"       # 备份目标目录: /ko/{hostname}
pods_log_copy_timeout = 1800        # 拷贝超时时间(秒)，/var/log/pods可能较大


def _load_nodes(resource_config: dict) -> list:
    """从资源配置中加载所有节点对象。

    返回:
        节点对象列表(dict配置转为Linux对象，支持已实现run方法的节点对象)
    """
    from libs.host import Linux

    hosts = resource_config.get("hosts", {})
    nodes_list = []

    for host_id, host_info in hosts.items():
        if isinstance(host_info, dict):
            linux_node = Linux(host_info)
            nodes_list.append(linux_node)
        elif hasattr(host_info, "run"):
            nodes_list.append(host_info)

    return nodes_list


def _get_node_hostname(node) -> str:
    """获取节点hostname。

    返回:
        hostname字符串(仅保留字母/数字/./-/_等合法字符)，获取失败返回空字符串
    """
    hostname = ""
    get_hostname = getattr(node, "getHostname", None)
    if callable(get_hostname):
        try:
            hostname = get_hostname() or ""
        except Exception:
            hostname = ""
    if not hostname:
        result = node.run({"command": ["hostname"], "timeout": 30})
        hostname = result.get("stdout") or ""

    for line in hostname.splitlines():
        line = line.strip()
        if line:
            # 过滤特殊字符，避免拼接shell命令时引入风险
            return re.sub(r"[^A-Za-z0-9._-]", "", line)

    return ""


def _backup_pods_logs(resource_config: dict) -> None:
    """将各节点的/var/log/pods目录复制到各节点本地的/ko/{hostname}目录下。

    规则:
        - hostname为各节点自身的hostname
        - 若/ko/{hostname}目录已存在，先删除再拷贝，强制覆盖且无需确认
        - 单个节点备份失败只记录告警，不影响其他节点和用例执行结果
    """
    nodes_list = _load_nodes(resource_config)
    if not nodes_list:
        logger.warning("资源配置中未找到可用节点，跳过pods日志备份")
        return

    logger.info(f"开始备份各节点的{pods_log_dir}目录到{pods_log_bak_base_dir}/{{hostname}}目录下，"
                f"共{len(nodes_list)}个节点")

    for node in nodes_list:
        node_desc = getattr(node, "nodeId", None) or getattr(node, "ip", "unknown")

        try:
            hostname = _get_node_hostname(node)
        except Exception as exc:
            logger.warning(f"节点{node_desc}获取hostname失败，跳过该节点的pods日志备份: {exc}")
            continue

        if not hostname:
            logger.warning(f"节点{node_desc}获取hostname为空，跳过该节点的pods日志备份")
            continue

        bak_dir = f"{pods_log_bak_base_dir}/{hostname}"
        # rm -rf先删除已存在的目标目录保证强制覆盖，cp -af递归拷贝并保留原属性，全程无交互确认
        command = (
            f"mkdir -p {pods_log_bak_base_dir} "
            f"&& rm -rf {bak_dir} "
            f"&& cp -af {pods_log_dir} {bak_dir}"
        )

        logger.info(f"节点{node_desc}(hostname={hostname})开始备份{pods_log_dir}目录到{bak_dir}")

        try:
            result = node.run({"command": [command], "timeout": pods_log_copy_timeout})
        except Exception as exc:
            logger.warning(f"节点{node_desc}(hostname={hostname})备份pods日志异常: {exc}")
            continue

        if result.get("rc") == 0:
            logger.info(f"节点{node_desc}(hostname={hostname})备份pods日志成功: {bak_dir}")
        else:
            logger.warning(f"节点{node_desc}(hostname={hostname})备份pods日志失败: "
                           f"{result.get('stderr') or result.get('stdout')}")


@pytest.fixture(scope="package", autouse=True)
def backup_pods_logs(resource_config: dict):
    """用例执行完后，将各节点/var/log/pods目录复制到/ko/{hostname}目录下。

    hostname为各节点的hostname；若/ko/{hostname}目录已存在则强制覆盖，无需确认。
    """
    yield
    _backup_pods_logs(resource_config)

