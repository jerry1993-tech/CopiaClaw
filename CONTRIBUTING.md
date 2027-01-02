# 参与贡献

感谢你关注 CopiaClaw。欢迎提交 Issue、修复 Bug、补充测试、改进文档或贡献新功能。

## 开始前

- 先搜索 [Issues](https://github.com/jerry1993-tech/CopiaClaw/issues)，避免重复工作。
- 较大的功能、公开接口、权限或架构变化，先在 Issue 或 [Discussions](https://github.com/jerry1993-tech/CopiaClaw/discussions) 讨论范围和方案。
- 一个 PR 只解决一个明确问题，不混入无关重构、格式化或顺手优化。
- 修改不熟悉的模块前，先阅读 [ARCHITECTURE.md](ARCHITECTURE.md)。

完整的 Fork、开发、测试、Review 和 PR 约定见 [AGENTS.md](AGENTS.md) 与 [ARCHITECTURE.md](ARCHITECTURE.md)，后端和前端补充规则见 [backend/AGENTS.md](backend/AGENTS.md) 与 [web/AGENTS.md](web/AGENTS.md)。

## 开发环境

CopiaClaw 使用 Docker Compose 管理开发环境。首次启动先运行初始化脚本生成 `.env` 并拉取镜像（Linux/macOS 使用 `bash scripts/init.sh`，Windows 使用 `scripts/init.ps1`），然后启动开发环境：

```bash
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 api
```

开发环境中 API 和 Web 默认支持热重载；开发拓扑以 `docker-compose.yml` 为准，生产与 CI 分别使用 `docker-compose.prod.yml` 和 `docker-compose.ci.yml`。

## 常用检查

```bash
make lint
make test
python3 scripts/verify_engineering_contracts.py
python3 -m unittest scripts.test_verify_engineering_contracts
git diff --check
```

涉及 API、数据库、worker、SSE、沙盒、对象或浏览器时，按 [AGENTS.md](AGENTS.md) 的证据规则和测试分层补充真实 integration 或 E2E。未执行的检查要在 PR 中说明原因，不要把未验证写成通过。

## Pull Request

PR 标题直接说明目标，正文使用仓库 PR 模板（`.github/PULL_REQUEST_TEMPLATE.md` 或非 Agent 提交使用的 `.github/PULL_REQUEST_TEMPLATE/non-agent.md`）写清背景、影响范围、验证命令、风险和未验证范围。UI 改动附真实页面截图或录屏；接口、配置或行为变化同步更新文档。非平凡改动还要记录事实 Owner、oracle、负向案例和未验证范围。

提交信息使用中文 Conventional Commit，例如：

```bash
git switch -c docs/improve-guides
git add <changed-files>
git commit -m "docs: 完善项目文档"
git push -u origin docs/improve-guides
```

## 问题反馈

- Bug 和功能建议：[GitHub Issues](https://github.com/jerry1993-tech/CopiaClaw/issues)
- 方案讨论：[GitHub Discussions](https://github.com/jerry1993-tech/CopiaClaw/discussions)
