# GitStore iOS 软件源自动更新

部署包里的 `site/source.json` 和 `site/source_mirror.json` 是可用的初始快照，不会自行刷新。部署后，GitHub Actions 以上次提交的快照为基线，计划每天北京时间 **04:17** 拉取上游、保存变更并发布。另有 **12:43** 的备用定时：如果当天已经有一次成功的 Pages 发布（包括手动更新），备用任务不再抓取或发布；无法确认当天已发布时照常补跑。两个定时都由 GitHub 执行，可能延迟或偶尔跳过；不需要 iPhone 或 Minis 保持运行。

## 首次部署

1. 登录 GitHub，新建一个**公开仓库**（例如 `gitstore-auto`），勾选 **Add a README file** 初始化默认分支。解压部署 ZIP，把**解压后的内容**放到仓库根目录，不要上传 ZIP 本身或套一层外目录。根目录应有 `README.md`、`update.py`、`upstream.py`、`ipa_metadata.py`、`site/` 和 `.github/workflows/update.yml`；两份源 JSON 都在 `site/` 下。
   - **电脑**：可用 GitHub Desktop 克隆后复制并提交/推送（macOS 按 `⌘⇧.` 显示 `.github`），也可从仓库网页 **Add file → Upload files** 上传。确认 `.github/workflows/update.yml` 没有漏传。
   - **iPhone**：在「文件」中点按 ZIP 解压，用 Safari 打开仓库网页上传普通文件（找不到菜单时请求桌面网站）。若不能上传整个 `site/` 文件夹，用 **Add file → Create new file** 创建 `site/.gitkeep`，再进入 `site/` 上传两份 JSON 和 `index.html`。若「文件」不显示 `.github`，可从 Minis 的工作流预览复制 YAML 全文；在仓库根目录用 **Create new file**，文件名填 `.github/workflows/update.yml` 后粘贴并提交到默认分支。
2. 进入仓库 **Settings → Pages → Build and deployment**，把 **Source** 设为 **GitHub Actions**，不是 **Deploy from a branch**。无需新建个人访问令牌（PAT）或 Secrets，也不要把凭据贴到聊天里。
3. 进入 **Actions → 更新软件源并发布到 Pages → Run workflow**，选默认分支（通常是 `main`）并运行。首次成功后，即使快照没有变化，也会发布。

## 手动补充项目

原站目录未收录、但公开 GitHub Releases 提供 `.ipa` 的项目，可以添加到仓库根目录的 `extra_repos.json`。每条填写 `owner` 和 `repo`，可选填 `description`、`category` 和 HTTPS `iconURL`。定时更新会同时检查这些项目；原站后来收录同一仓库时不会重复添加。

## 订阅与排查

以用户 `user`、仓库 `gitstore-auto` 为例，把用户名和仓库名换成自己的，路径不含 `/site/`：

- 直连版：`https://user.github.io/gitstore-auto/source.json`
- 镜像版：`https://user.github.io/gitstore-auto/source_mirror.json`

等 Actions 成功后，先用浏览器打开两个地址确认能看到 JSON，再把其中一个添加到全能签或其他兼容客户端。在源菜单中可手动刷新以重新读取已发布的快照；若要立刻检查上游更新，请在 GitHub 点 **Run workflow**。

- 上游个别项目读取失败时保留其旧条目；目录拉取失败会中止。如果某次运行失败，已发布的上一成功版本仍可使用；从未成功部署时则需先排错再运行。
- 找不到 **Run workflow**，先检查工作流是否在默认分支、仓库是否启用了 Actions。地址返回 `404`，检查 Pages 的 **Source**、部署状态和 JSON 路径。如果分支保护或规则集拒绝推送，需要允许此仓库的 Actions 工作流写入默认分支；修正后重新点 **Run workflow**。
- 公开仓库连续 **60 天无仓库活动**，GitHub 会停用定时工作流；可到 **Actions** 重新启用。参见 [GitHub 的定时触发说明](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)。
