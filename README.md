# Lin-Skills

个人 Agent Skills 管理仓库：将**个人原创/持续打磨的品味技能**与**开源上游技能**（Git Submodules）分层管理，并一键同步到 `~/.agents/skills/` 以及 Claude Code、Codex、Gemini/Antigravity 三端。

## 目录结构

- `my-skills/`：个人原创与持续迭代的技能（直接由本仓库追踪）
  - `pretty-figure`：论文/教材机制图、色彩克制简洁清晰的顶会论文风代码数据图（含 `scripts/pub_chart_style.py`）与 PPT 单页视觉美学规范
  - `pretty-handwrite`：顶会级学术论文叙事结构、微观可读性四维与 50% 缩放视角 LaTeX 版式精修规范
  - `pretty-ui`：HTML 与 Web 界面视觉美学、字体字号底线与单屏专注规范
  - `prettyppt`：高信息密度、去 AI 味技术与学术汇报 PPT 编排、无损合成、转可编辑 `.pptx` 与演讲者备注/PDF 交付工作流
  - `x-reader`：轻量两级免登录 X/Twitter 读取器（`api.fxtwitter.com` 免费取短文与真实外链 + Grok `x_search` 读 X Articles 长文与评论区；本地 `config.yaml` 已加入 `.gitignore`）
- `vendor/`：通过 `git submodule` 追踪的开源上游技能仓库
  - `Supervisor-Skills`（[HKUSTDial/Supervisor-Skills](https://github.com/HKUSTDial/Supervisor-Skills)）：科研写作与评审全家桶（12 个技能，含 `drawio-reconstruction`、`rebuttal-guidance` 等）
  - `modern-web-guidance`（[GoogleChrome/modern-web-guidance](https://github.com/GoogleChrome/modern-web-guidance)）：现代前端 HTML/CSS/JS 最佳实践
  - `vercel-skills`（[vercel-labs/skills](https://github.com/vercel-labs/skills)）：`find-skills`
  - `rea`（[morluto/rea](https://github.com/morluto/rea)）：`reverse-engineer-anything`
  - `wechat-article-to-markdown`（[jackwener/wechat-article-to-markdown](https://github.com/jackwener/wechat-article-to-markdown)）：微信公众号文章抓取转 Markdown
  - `baoyu-skills`（[JimLiu/baoyu-skills](https://github.com/JimLiu/baoyu-skills)）：宝玉开源内容创作与自动化技能合集（22 个 `baoyu-*` 技能，含配图、信息图、幻灯片、翻译、多平台发布与抓取等）
  - `pstack`（[backnotprop/pstack](https://github.com/backnotprop/pstack)）：按需精选 `reframe`、`unslop`、`technical-writing`、`teach`（含依赖 `how`、`why`）
- `install.sh`：一键安装与更新软链接脚本（保留本地私有技能与宿主自带技能，不误删）

## 快速上手

### 1. 新机器首次安装

```bash
git clone --recurse-submodules https://github.com/Tswatery/Lin-Skills.git ~/code/Lin-Skills
cd ~/code/Lin-Skills
./install.sh
```

### 2. 一键拉取所有开源上游更新并同步

```bash
cd ~/code/Lin-Skills
./install.sh --update
```

如上游有更新，可按需提交子模块指针：

```bash
git add vendor/
git commit -m "chore: update upstream skill submodules"
git push
```

### 3. 持续迭代个人技能

直接编辑 `my-skills/` 下的文件（因本地各端均为软链接，修改立即生效），然后 `git commit && git push` 即可跨设备同步。
