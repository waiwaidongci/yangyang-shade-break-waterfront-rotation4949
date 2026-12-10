# 滨水导览志愿岗的遮阴轮班候选的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rank-waterfront-shade-rotation` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-waterfront-guide-roster` | `accepted` |
| 2 | `publish-shade-rotation-supply` | `version` |
| 3 | `measure-waterfront-coverage` | `revision`、`incident_count` |
| 4 | `rank-waterfront-shade-rotation` | `status`、`revision` |
| 5 | `measure-waterfront-coverage` | `revision`、`opened` |
| 6 | `diagnose-incidents` | `incident_count` |
| 7 | `release-guide-rotation` | HTTP 409 |
| 8 | `rank-waterfront-shade-rotation` | `status`、`options` |
| 9 | `measure-waterfront-coverage` | `revision`、`closed` |
| 10 | `compare-invariant-residuals` | `changed_rule_count` |
| 11 | `rank-waterfront-shade-rotation` | `status`、`revision` |
| 12 | `release-guide-rotation` | `status`、`revision` |
| 13 | `inspect-release` | `current_validity` |

## 两场撞期的开场仲裁演示

`fixtures/openings.json` 是第二段演示：`python3 -m service --db state/openings.sqlite3 demo --scenario fixtures/openings.json`。二十名志愿者共用一个人手池，散客场（`walk-in`，未收款、临近停售）与团客场（`group-tour`，已收款）就同一时段各申请五个岗点，人手只够一场。演示依次展示：两场申请都得 `ready`；`inspect-recommendation` 下散客场为 `staff_reserved`（含让位原因），团客场为 `ready`；散客场签发被 409 拒绝；团客场签发成功；散客场再查为 `options_committed`，按剩余人手重新申请返回 `no_match`。
