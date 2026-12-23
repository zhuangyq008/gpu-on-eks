"""应用和 GPU 优先放在同一个 AZ，减少跨 AZ 流量费（advanced.network.az_affinity: prefer-gpu-az）。

是「优先」不是「必须」：首选 AZ 没有容量时照样去另一个 AZ。GPU 经常没货，锁死一个 AZ 会让扩容和回退失效。

- vLLM：nodeAffinity 优先首选 AZ，不再按 AZ 打散
- 客户应用：多一个只在首选 AZ 的通用节点池，权重更高，新节点先从这里开；开不出来再用原来的 general
- 不改 general 的 AZ 范围：改了会被 Karpenter 当成漂移，把客户正在用的节点全部换掉
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

SPREAD, PREFER_GPU_AZ = "spread", "prefer-gpu-az"
ZONE_KEY = "topology.k8s.aws/zone-id"


def gpu_zone(config: Mapping[str, Any]) -> str:
    """首选 AZ：主力 GPU 机型所在的 AZ；有多个时选可用 GPU 机型最多的，再相同就按配置里的顺序。"""
    profiles = config["gpu"]["profiles"]
    order = [z["zoneId"] for z in config["zones"]]
    candidates = [z for z in order if z in profiles[0]["zoneIds"]]
    if not candidates:
        raise ValueError("主力 GPU 机型不在所选的 AZ 里，部署配置可能被改过")
    return max(candidates, key=lambda z: (sum(z in p["zoneIds"] for p in profiles), -order.index(z)))


def preferred_zone(config: Mapping[str, Any]) -> Optional[str]:
    """没有启用时返回 None。"""
    mode = config["advanced"]["network"].get("az_affinity", SPREAD)
    return gpu_zone(config) if mode == PREFER_GPU_AZ else None


def zone_preference(zone: str) -> Dict[str, Any]:
    """Pod 的 affinity：优先这个 AZ。Karpenter 会先按它开节点，开不出来再放宽。"""
    term = {"matchExpressions": [{"key": ZONE_KEY, "operator": "In", "values": [zone]}]}
    return {
        "nodeAffinity": {
            "preferredDuringSchedulingIgnoredDuringExecution": [{"weight": 100, "preference": term}]
        }
    }
