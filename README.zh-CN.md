# FuseCue · 企业官网与销售工作台

<img src="docs/brand/fusecue-logo.png" alt="FuseCue 标志" width="360" height="116">

[English](README.md) · [查看示例官网](https://vorntek.com/) · [下载源码](https://github.com/rutther/FuseCue/releases/tag/v0.2.0-rc.9) · [开始安装](#隔离安装)

一套供 B2B 企业自行部署的官网和客户管理系统。客户在产品页提交需求后，销售可以在同一个后台看到客户提交咨询的页面、分配跟进人，并把这次咨询继续跟进为商机。

[![示例企业官网首页，包含产品目录和项目咨询入口](docs/screenshots/example-website.jpg)](https://vorntek.com/)

*图中展示的是一家虚构的工业自动控制系统集成商。部署时可以使用自己的企业名称、产品目录和表单。*

## 可以用它做什么

| 工作区 | 主要功能 |
| --- | --- |
| 企业官网 | 发布多语言产品页、规格、图片和 3D 展示，配置咨询表单。文章可以先预览，再发布。 |
| 销售跟进 | 查看客户提交的原文和来源，分配负责人、安排下一步，关联企业、联系人和商机。 |
| 营销获客 | 管理广告平台资产，在关系图中查看获客方案关联了哪些网页、表单和投递目标。 |
| 邮件提醒 | 连接企业已有的发件邮箱，为新线索或跟进超时分别设置收件人、邮件主题和正文。可先试发，再开启自动提醒。 |
| 客户会话 | 按需安装连接器，从主后台进入会话工作区。会话服务支持部署在另一台服务器。 |

### 销售工作台

[![销售线索队列和详情，关键信息已遮盖](docs/screenshots/lead-record.png)](docs/screenshots/lead-record.png)

*图中使用演示线索，姓名、联系方式、账号和提交细节均已遮盖。*

### 引导式闭环关系图

[![两条演练闭环共用一张表单，分别关联落地页、销售线索和回传目标](docs/screenshots/guided-loop.png)](docs/screenshots/guided-loop.png)

*进入「营销 → 引导式闭环 → 关系图」，沿连线就能看到客户从哪个页面提交询盘、使用哪张表单，以及对应的回传目标。图中两个方案共用一张表单，均为演练草稿，未向 Meta 发送事件。*

[打开演示站关系图](https://vorntek.com/admin/marketing/guided-loop/#/loops?view=relations)（需要后台账号）。

## 隔离安装

从[发布页](https://github.com/rutther/FuseCue/releases/tag/v0.2.0-rc.9)下载源码并解压。准备一台装有 Python 3、Docker Engine 和 Docker Compose 的 Linux 主机，在解压后的目录执行以下命令。

```sh
python3 scripts/build_vorntek_site.py
python3 scripts/configure.py
docker compose build
docker compose up -d
docker compose ps -a
docker compose exec crm python manage.py createsuperuser
```

浏览器打开 `http://localhost:8088/` 查看官网，用刚创建的账号登录 `http://localhost:8088/admin/` 进入后台。初次安装包含示例网站，客户库为空。邮件、广告和 WhatsApp 外发默认关闭。

对外开放网站前，请配置 [HTTPS](docs/HTTPS_PROXY.md)、[站点参数](docs/CONFIGURATION.md)和[备份](docs/BACKUP_RESTORE.md)。已有部署请按[升级指南](docs/UPGRADE.md)操作，保留数据库、上传文件及加密密钥。

## 文档

- **配置业务**　[账号与日常管理](docs/ADMINISTRATION.md) · [咨询表单](docs/CONFIGURABLE_INQUIRIES.md) · [导入可选演示数据](docs/EXAMPLE_DATA.md)
- **接入服务**　[启用线索邮件](deploy/plugins/README.md#线索邮件) · [安装插件](deploy/plugins/README.md) · [独立会话服务](services/conversations/README.md)
- **维护与贡献**　[后台任务](docs/BACKGROUND_TASKS.md) · [故障排查](docs/TROUBLESHOOTING.md) · [开发指南](docs/DEVELOPMENT.md) · [参与贡献](CONTRIBUTING.md)

<details>
<summary>从源码运行网站交互测试</summary>

```sh
npm --prefix apps/crm/flow-ui ci
node --test scripts/test_measurement.mjs scripts/test_form_status.mjs scripts/test_credential_receipt.mjs scripts/test_vorntek_form.mjs
```

开发指南中另有 Python、PostgreSQL 和浏览器测试的运行步骤。

</details>

## 许可证

项目代码使用 [MIT 许可证](LICENSE)。随附组件和素材遵循各自的[第三方声明](THIRD_PARTY_NOTICES.md)。
