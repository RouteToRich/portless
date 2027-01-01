# The test system

A second PortLess next to the live one, for trying a new version or training a person. Nothing in it is real:
partners answer from stubs and no e-mail, message or paid search leaves it. It costs nothing on the free plans
of Vercel and MongoDB Atlas.

`TEST_SYSTEM=true` makes the app refuse to start when it could touch the live one: the live database, or any real
mailbox, bot or partner key (`shared/test_system.py`). The console shows "Test system" on every page.

## Set it up once (about 20 minutes)

1. **Database.** In MongoDB Atlas create a second free cluster, or a user of the existing one that may read and write
   only the database `portless_test`.
2. **Backend.** In Vercel: Add New, Project, the repository `portless` a second time. Name it `portless-test`.
   Settings, Git: choose which branch it follows. `main` shows every version as soon as it is pushed.
   Do **not** copy the settings of the live project. Enter only these:

   | Setting | Value |
   |---|---|
   | `TEST_SYSTEM` | `true` |
   | `MONGO_URI` | the address from step 1 |
   | `MONGO_DB_NAME` | `portless_test` |
   | `LLM_GATEWAY_URL`, `LLM_GATEWAY_EMAIL`, `LLM_GATEWAY_PASSWORD`, `LLM_GATEWAY_ACCOUNT_ID` | as in the live project |
   | `AUTH_PORTLESS_EMAILS` | who may sign in |
   | `FRONTEND_URL` | the address of the test console (step 3) |

3. **Console.** Add the repository `portless-ui` a second time, named `portless-ui-test`, with
   `VITE_PORTLESS_ACCOUNT_ID` as in the live project and `VITE_API_BASE_URL` = the address of the test backend.
   Put the console's address into `FRONTEND_URL` of the backend and redeploy the backend.
4. Open the console. The yellow line "Test system" must be there. If it is missing, do not use it.

## Use it

- Look at a new version: `python scripts/smoke_check.py --base https://<test backend>`.
- Inspection, ship, escrow and supplier payments answer at once from stubs. The long way with simulated partners is
  the test catalogue (`scripts/catalogue_tests.py`), which needs no test system.
- Start again from nothing: delete the database `portless_test` in Atlas.
