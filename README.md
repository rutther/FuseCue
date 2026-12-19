# FuseCue · B2B Website & Sales Workspace

<img src="docs/brand/fusecue-logo.png" alt="FuseCue logo" width="360" height="116">

[简体中文](README.zh-CN.md) · [Live example site](https://vorntek.com/) · [Downloads](https://github.com/rutther/FuseCue/releases/tag/v0.2.0-rc.9) · [Installation](#isolated-quick-start)

An open-source, self-hosted company website and CRM for B2B sales teams. Publish a product catalogue, collect inquiries from its pages, and give the sales team one place to assign leads, track conversations and agree on the next step.

[![An example company website with a product catalogue and an inquiry button](docs/screenshots/example-website.jpg)](https://vorntek.com/)

*The example website shows a fictional industrial controls integrator. Your installation has its own company name, catalogue, forms and customer records.*

## From an inquiry to a sale

| Workspace | What your team can do |
| --- | --- |
| Website & content | Publish multilingual pages, product specifications, photos, 3D models and inquiry forms. Preview articles before publishing. |
| Sales | See the original inquiry and its source, assign an owner, schedule follow-up and link the lead to a company, contact or opportunity. |
| Marketing | Connect advertising assets and see which pages, forms and destinations belong to each acquisition plan. |
| Email notifications | Connect your SMTP mailbox. Choose which inquiries trigger email, the recipients, subject and message. Test delivery before enabling automatic notifications. |
| Conversations | Install the optional connector to use a separately hosted conversation service from the sales workspace. |

### Sales workspace

[![Lead queue and details with identifying fields masked](docs/screenshots/lead-record.png)](docs/screenshots/lead-record.png)

*Demo leads with names, contact details, account names, and submission details masked.*

### How landing pages connect to sales

[![Two demo acquisition plans share a form and route inquiries into sales](docs/screenshots/guided-loop.png)](docs/screenshots/guided-loop.png)

*In Marketing → Guided loop, choose Relationship view. These two drafts share a form. Follow a branch to see its pages, sales leads and intended return destination. The demo sends no events to Meta.*

[Open the relationship view on the demo site](https://vorntek.com/admin/marketing/guided-loop/#/loops?view=relations) (staff sign-in required).

## Isolated quick start

Download and extract a [source release](https://github.com/rutther/FuseCue/releases/tag/v0.2.0-rc.9). On a Linux host with Python 3, Docker Engine and Docker Compose, run these commands from the extracted directory:

```sh
python3 scripts/build_vorntek_site.py
python3 scripts/configure.py
docker compose build
docker compose up -d
docker compose ps -a
docker compose exec crm python manage.py createsuperuser
```

Open the website at `http://localhost:8088/` and sign in to `http://localhost:8088/admin/` with the account you just created. The first installation includes the example website and an empty customer database. Email, advertising and WhatsApp delivery start disabled.

For public access, configure [HTTPS](docs/HTTPS_PROXY.md), the [site settings](docs/CONFIGURATION.md) and [backups](docs/BACKUP_RESTORE.md). For an existing installation, follow the [upgrade guide](docs/UPGRADE.md) to preserve your database, files and encryption keys.

## Documentation

- **Set up the workspace** · [Administration and roles](docs/ADMINISTRATION.md) · [Inquiry forms](docs/CONFIGURABLE_INQUIRIES.md) · [Optional example records](docs/EXAMPLE_DATA.md)
- **Connect services** · [Lead email setup](deploy/plugins/README.md#线索邮件) · [Plugin installation](deploy/plugins/README.md) · [Standalone conversations](services/conversations/README.md)
- **Operate and contribute** · [Background tasks](docs/BACKGROUND_TASKS.md) · [Troubleshooting](docs/TROUBLESHOOTING.md) · [Developer guide](docs/DEVELOPMENT.md) · [Contributing](CONTRIBUTING.md)

<details>
<summary>Run the website interaction tests from a source checkout</summary>

```sh
npm --prefix apps/crm/flow-ui ci
node --test scripts/test_measurement.mjs scripts/test_form_status.mjs scripts/test_credential_receipt.mjs scripts/test_vorntek_form.mjs
```

The developer guide covers the Python, PostgreSQL and browser suites.

</details>

## License

Project code is available under the [MIT License](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for bundled components and assets.
