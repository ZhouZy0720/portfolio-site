# 小组项目作品集展示与管理网站

本地 Flask + SQLite 网站。公开端提供主页、作品列表与组合筛选、项目详情、关于小组；内部端由三位成员使用各自账号维护项目、图片、发布状态、精选顺序及公开资料。

项目正文按纯文本保存、自动转义显示；源码与报告只使用外部链接或运行说明，网站不上传、不执行任何程序。

## 环境要求

- Python 3.10 及以上（已在 3.12 / 3.14 上验证）
- 依赖见 `requirements.txt`：Flask 3.x、Pillow 11+（用于图片校验与重新编码）

## 安装、初始化、启动

在本目录执行：

```powershell
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python -m portfolio.app init-users
.\.venv\Scripts\python -m portfolio.app
```

初始化时依次输入三位成员不同的登录名、公开姓名和密码（至少 10 位）。没有预置通用密码，也没有访客注册。

浏览器打开 <http://127.0.0.1:5002>。服务默认只监听本机 `127.0.0.1`，公网部署不属于 P0。

## 数据与备份

首次运行会自动创建：

| 路径 | 内容 |
| --- | --- |
| `data/portfolio.sqlite3` | 数据库（账号、项目、标签、分工） |
| `data/media/` | 上传并重新编码后的图片 |
| `data/secret.key` | 会话签名密钥 |

这三者**都不进 Git**，请单独备份。若已有账号，`init-users` 会停止以避免覆盖。

管理端流程：先新建草稿 → 上传封面和截图 → 补齐内容 → 发布。首页精选在“项目管理”底部按项目编号排序。删除是逻辑删除，P0 不提供恢复界面。

## 安全约束

- 图片只允许 JPEG/PNG/WebP，单张不超过 5 MiB；后端核验 MIME、扩展名及真实可解码内容，并重新编码后存储。
- 草稿与已撤回项目的图片不允许访客直接读取。
- 所有写入操作均校验成员会话与 CSRF 令牌。
- 项目正文一律转义输出，不渲染 HTML。

## 测试

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

测试覆盖公开边界、登录与 CSRF、草稿发布、筛选、精选、撤回、逻辑删除、图片鉴权与重启后读取。

P1 的公网部署、PDF 下载和操作日志没有纳入本版。
