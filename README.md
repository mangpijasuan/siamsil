<div align="center">

# SIAMSIL LINGUISTICS
**Digital home for the Zomi language**

*A community-centered language platform for dictionary lookup, translation retrieval, Bible reading, and learning resources.*

[![Next.js](https://img.shields.io/badge/Next.js-black?style=for-the-badge&logo=next.js&logoColor=white)](#)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=FastAPI&logoColor=white)](#)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-316192?style=for-the-badge&logo=postgresql&logoColor=white)](#)

[Current Features](#what-is-live-release-1) • [Quick Start](#quick-start) • [Architecture](docs/ARCHITECTURE.md) • [Roadmap](docs/ROADMAP.md)

</div>

---

> [!IMPORTANT]  
> **Project Status:** Siamsil currently ships as a web-first project. Translation and Siamsil AI use retrieval rather than unrestricted Zomi generation. Unverified machine-translated corpus content is clearly identified. Native iOS/Android clients are planned, not released.

## 📖 About Siamsil
Siamsil is a web-first, API-first language platform. Its target architecture is mobile-first with Expo apps for iOS and Android. 

* **Durable product rules:** [`docs/PRODUCTION_MASTER_BUILD_PROMPT.md`](docs/PRODUCTION_MASTER_BUILD_PROMPT.md)
* **Master data format:** [`docs/SZSF.md`](docs/SZSF.md) (Siamsil Zomi Standard Format)
* **Status & Roadmap:** [`docs/IMPLEMENTATION_ROADMAP.md`](docs/IMPLEMENTATION_ROADMAP.md)

<details>
<summary><b>Click to view all documentation links</b></summary>

*   Target architecture and migration plan: `docs/ARCHITECTURE.md`
*   Mobile and language-AI target architecture: `docs/MOBILE_AI_ARCHITECTURE.md`
*   Data rights register: `docs/DATA_RIGHTS.md`
*   Human evaluation sets: `docs/EVALUATION_SET.md`
*   Identity and authorization setup: `docs/IDENTITY_AND_AUTHORIZATION.md`
</details>

## 🚀 Quick Start (Docker)
Build the language database once, then start the complete local stack:

```bash
# 1. Install ML dependencies
pip install -r ml_pipeline/requirements.txt

# 2. Build the language database (SQLite)
python ml_pipeline/scripts/build_language_db.py

# 3. Start the stack (Web: 3002, API: 8001, DB: 55433)
docker compose up --build

## License

The source code is released under the [MIT License](LICENSE). Language data, Bible text, lyrics, brand assets and models are **not** covered; see [LICENSE-SCOPE.md](LICENSE-SCOPE.md) and [data rights](docs/DATA_RIGHTS.md).
