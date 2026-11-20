# WizBot

WizBot is a WhatsApp Business chatbot platform. Businesses connect their WhatsApp Business number, load their own knowledge (documents, FAQs, web pages) into a vector database, and WizBot answers customer messages on WhatsApp using that knowledge.

It has two main parts:

- **Messaging API** (`services/api/`): a Python FastAPI service that receives WhatsApp webhooks, stores conversations in Postgres (SQLAlchemy), and generates replies.
- **Admin interface** (`apps/admin/`): where a business signs in, connects WhatsApp, and manages its knowledge base.

Work is tracked in Jira, in the [WIZ space](https://kelotech.atlassian.net/jira/software/projects/WIZ).

## Repository layout

```
wizbot/
├── services/
│   └── api/            FastAPI messaging service (WIZ-7)
├── apps/
│   └── admin/          Admin interface (WIZ-1), placeholder for now
├── tests/
│   └── acceptance/     Cross-service acceptance tests (WIZ-17)
├── .github/
│   ├── workflows/      GitHub Actions CI (WIZ-18)
│   ├── ISSUE_TEMPLATE/ Bug and feature templates
│   └── pull_request_template.md
├── .env.example        Every environment variable, with placeholder values
├── CONTRIBUTING.md     Branch, commit and PR rules
└── README.md
```

## Quick start

```bash
git clone git@github.com:naveenk87/wizbot.git
cd wizbot
cp .env.example .env    # then fill in real values locally; .env is git-ignored
```

- To work on the API, go to `services/api/` (setup instructions land with WIZ-8).
- To work on the admin interface, go to `apps/admin/`.
- Acceptance tests live in `tests/acceptance/`. Run them with `make test-acceptance` (needs Docker and Python 3.12+), see [tests/acceptance/README.md](tests/acceptance/README.md).

Before opening a pull request, read [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Proprietary. All rights reserved. See [LICENSE](LICENSE).
