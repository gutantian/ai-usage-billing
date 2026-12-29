# PR 检查清单

## 变更说明

<!-- 一两句话说清本 PR 做了什么、为什么；涉及计费逻辑的请附设计取舍 -->

## 检查清单

- [ ] 测试全绿：本地 `uv run pytest -q` 与 CI test job 均通过（新增逻辑已补测试）
- [ ] 改动 Chart 时 `helm template billing deploy/helm/billing`（含/不含内置 PostgreSQL 两种场景）渲染通过
- [ ] 涉及计费逻辑（授权 / 捕获 / 用量上报 / 对账）时，已附对账验证说明（余额=账本、冻结=预授权、用量金额一致）
- [ ] 如有部署验证，已更新 `docs/evidence.md`（环境、步骤、截图/输出）
- [ ] 已在 `CHANGELOG.md` 的 Unreleased 段登记（Added / Changed / Fixed / Security）

## 备注

<!-- 关联 issue、风险提示、需要评审重点看的地方 -->
