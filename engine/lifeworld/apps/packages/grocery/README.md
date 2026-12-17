# 禾鲜 grocery

禾鲜是平台 operator 与门店 provider 分离的生鲜应用：`organization:hexian-grocery-platform` 负责应用与结算入口，实际商品、库存和履约来自 `provider_ref` 门店。

## 结算真实性

搜索结果是即时零售场景下可短时陈旧的 catalog projection，携带 `source`、`source_version`、`last_synced_at`、`observed_at`、`effective_at`、`confidence`、`ttl_sec`、`sync_latency_sec`。购物袋会重读库存；提交订单时重新读取 canonical catalog offer/price 与 inventory，库存或价格变化会拒绝下单并要求刷新。订单记录保存 `price_authority`、`inventory_authority`、`settlement_authority` 和 provider/operator 绑定。

## 业务负向路径

数量必须为 1–99 的整数；购物袋不能混合门店；地址不可配送、商品下架、库存变化、订单不存在、重复取消和退款金额越界均返回可解释状态，不会伪造成功。订单取消会释放预留并发起退款；退款使用幂等引用。

## 客服与补货

`contact_support` 通过 peer `communications.compose` 发起请求；未安装通信应用或未授予 capability 时明确返回集成需求。客服交付状态（sent/delivered/read/accepted）与工作时间、response SLA 由通信应用或门店客服提供。客服不能直接承诺补货：必须先改变权威 inventory，再经过声明的 catalog 同步延迟后，搜索投影才显示可售。
