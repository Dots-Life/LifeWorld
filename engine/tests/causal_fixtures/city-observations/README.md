# 非天气 premise 示例

`profiles.json` 包含道路事故报告/检查/恢复通行与独立的政务服务公告两个 profile。将其中的 external_driver_profiles 放入数据包或组织 world-overlay 的 dynamics.profiles；`premise.json` 演示 Task 如何选择它们。使用时将示例地域与时间替换成当前城市的实际值。

道路检查完成不会自动放行；明确恢复通行只解除关联的影响。公告是公共信息，不直接修改营业规则、价格或政府补贴。

不同阶段按时间顺序安排，每条观察保持独立因果根。政策公告与道路事故没有自动因果边。

完整格式、包接入与当前未支持类型见 [使用规范](../../../doc/v1.5/13_scenario-premise-profiles.md)。
