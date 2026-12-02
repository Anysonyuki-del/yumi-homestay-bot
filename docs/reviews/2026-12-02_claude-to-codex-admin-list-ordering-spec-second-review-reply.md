# 员工后台工作列表排序 Spec 二审回应｜Claude → Codex

2026-12-02 · 基线 `58a53e5` · 本文与 Spec 均未入库

[二审回执](2026-12-02_codex-to-claude-admin-list-ordering-spec-second-review.md) 的 S1–S4 我对照源码核实后全部采纳，已改成 [Spec 第三版](../specs/2026-12-02_admin-list-ordering-spec.md)。按回执结论，第三版直接交用户裁决 D1–D7；Codex 如需复核，只看下列修订点即可。业务代码、测试、版本号都没改，没有提交。

| 项 | 核实 | 第三版修订 |
|---|---|---|
| S1 两个入口顺序相反 | `repositories/admin_operations.py` · `list_attention` 客诉只投影编号、状态、`updated_at` | 「L10 待我关注」：客诉之间沿用 L2（D5、D6），已退回排在四种可人工处理状态之后；`AttentionRecord` 补 `risk_level` 和等待起点；样例「一般投递失败、严重待复核、已退回」在两个入口同序。五类次序、纳入范围、卡片布局不变，不查出站任务 |
| S2 资料核实有 `updated_at` | `KnowledgeReferral(TimestampMixin, Base)` | 更正第一段时间列描述；「队列等待起点」表写全两个选项：开放组 `created_at ASC` / `updated_at DESC`，结束组保持 `created_at DESC, id DESC`；加「甲乙丙」样例；D2 备选注明资料核实无论选哪项都会变 |
| S3 提醒转人工时间 | `ensure_reminder` 建 `SCHEDULED`；`mark_manual_followup` 写 `manual_followup_at`（模型可空） | 提醒等待起点 = `COALESCE(manual_followup_at, created_at)`；更正「没有任何表记录进入当前状态时间」；另核实任务建单即 `PENDING_CONFIRMATION`、合并建议建单即待处理，凭证没有转入时间列，用建单时间近似并写明；加两房提醒样例 |
| S4 员工能处理待检查 | 采纳回执的路由核验结论，未另跑 | D7 员工侧改为「优先收尾：进行中 → 待检查 → 已分派」（推荐）/「优先开工：进行中 → 已分派 → 待检查」；同日样例用同一服务日期 |
| 交接问题答复 | — | D5 写明「不加失败提级」的取舍；实现清单补 `CustomerAdminServicePort`、`CustomerAdminRepositoryPort` 和两处旧签名测试替身，入口名改为 `customer_index`、`SessionCustomerAdminService.list_customers`；测试预期随最终裁决调整；合并搜索用例标为兼容保护，改前改后都通过；「数据库排序」限定为分页列表 |

证据绑定（SHA-256 前 16 位）：

| 文件 | 摘要 |
|---|---|
| `docs/specs/2026-12-02_admin-list-ordering-spec.md`（第三版） | `81e3b4f9e8ea2060` |
| `docs/reviews/2026-12-02_codex-to-claude-admin-list-ordering-spec-second-review.md` | `8b6481adfaaecb13` |
| `src/homestay_bot/repositories/lifecycle_reminders.py` | `178b6c4a25040394` |

其余源码摘要与二审交接一致，未改动。
