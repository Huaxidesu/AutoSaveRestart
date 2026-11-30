from __future__ import annotations

import json
import socket
import time
from typing import Optional

from .config import ProxyMaintenanceConfig


class ProxyMaintenanceError(Exception):
    pass


def request_maintenance(config: ProxyMaintenanceConfig, active: Optional[bool] = None) -> bool:
    request = {
        "op": "maintenance_status" if active is None else "maintenance_set",
        "server": config.server,
        "token": config.token,
    }
    if active is not None:
        request["active"] = active
    if active is True:
        request["message"] = config.message
    deadline = time.monotonic() + 2.0
    try:
        with socket.create_connection(("127.0.0.1", config.port), timeout=2.0) as connection:
            connection.settimeout(max(0.001, deadline - time.monotonic()))
            connection.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
            line = bytearray()
            while b"\n" not in line and len(line) < 4096:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                connection.settimeout(remaining)
                chunk = connection.recv(4096 - len(line))
                if not chunk:
                    break
                line.extend(chunk)
        if b"\n" not in line:
            raise ProxyMaintenanceError("未收到完整的代理回执")
        response = json.loads(line.partition(b"\n")[0].decode("utf-8"))
    except OSError as error:
        raise ProxyMaintenanceError("无法在时限内完成本机代理通信") from error
    except (ValueError, RecursionError) as error:
        raise ProxyMaintenanceError("代理回执不是有效的 JSON") from error
    if (not isinstance(response, dict) or response.get("ok") is not True
            or response.get("server") != config.server or type(response.get("active")) is not bool
            or (active is not None and response["active"] is not active)):
        # 不转发代理原始文本，避免泄露密钥或控制台控制字符。
        raise ProxyMaintenanceError("代理未确认所请求的子服及维护状态")
    return response["active"]
