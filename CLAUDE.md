# PharmaFlow - project guide for Claude

Read this first. It exists so you do not need to re-explore the repo. Read only the files/line ranges a task needs.

## What this is
Fax prescription intake for Canadian pharmacies using Kroll (SQL Server, no public API).
Three parts:
1. **`helper/flow.py`** + **`helper/agent_*.py`** - the server agent (Python). `flow.py` is the main loop and the command line (and holds `AGENT_CODE_VERSION`); the parts: `agent_base` (settings, logging, config), `agent_store` (SQLite state, spool, automation rules), `agent_images` (fax pages), `agent_kroll` (ALL Kroll SQL), `agent_cloud` (cloud calls), `agent_learning` (staff corrections, shadow report, sig style), `agent_match` (patient match, doctor/drug picks), `agent_update` (self-update). Polls Kroll SQL, reads fax images, talks to the cloud, learns from staff. Tests patch them as one through `tests/_env.Everywhere`.
2. **`helper/workstation_helper.py`** - keystroke helper on a workstation (types into Kroll after staff verify). The Kroll screen code is in four parts, each with a map at its top: `kroll_text.py` (pure logic: dates, `match_row`, `history_match`, pack sizes; screen ids), `kroll_screen.py` (Kroll's windows, `snapshot`, the fax list), `kroll_rx.py` (history pick, F5 drug, Sig/Qty boxes, doctor search), `kroll_fax.py` (opening a fax); `kroll_driver.py` is only the test command line. Tests patch them as one through `tests/_env.Everywhere`. Not used in SHADOW mode. Kroll entry is guided: `KrollGuidedDialog` calls `/autofill` with `step` = patient|doctor|drug|sig|qty (Rx Dropoff Form); the history step picks the drug's row itself.
   Open-fax: `match_row` finds the fax row by the SENDER's number (`sender_number`: the first number in Kroll's description; the bracket number can be the fax service's shared line) and the closest time within 10 min (the database time is when a long fax finished arriving); a miss says what it looked for and what Kroll listed. `kroll_fax.open_fax_as_prescription`: Kroll's highlight, preview and F2 target can disagree, so after F2 the Sort Pages window's Date is compared with the fax row; a different fax is closed unprocessed (`close_sort_window`) and selected again with the keyboard (`select_row_keys`), then it stops. The Sort Pages destination ('Use to process prescription(s)', `choose_destination`) is tried 4 ways, each checked: UIA select, the drop-down's popup list, the keyboard one item at a time, the win32 combo message; if none works it waits up to 75 s for staff to pick it and press Process, then carries on (the app waits 3 min for open-fax). Doctor step: untick Kroll's 'Advanced' search and type `#<licence>` in the main box (Kroll's licence syntax), bare licence as fallback, then Enter picks the top doctor (once more if the list is still up). History step: Shift+F3 opens Kroll's Patient Profile (ALL Rxs, no search box; single letters are commands there: I = inactivate, F = refill, D = detail, so NOTHING is typed). `pick_from_history` reads the rows (Ctrl+Home, then Page Down), `history_match` finds the most recent row whose drug cell has one of Kroll's product names for it (`history_names` from the app's DIN candidates) or the generic, at the same strength; it clicks that row and presses Enter, else Esc and 'not in the patient's history' (the app then goes to the new-drug step). When Kroll does not expose that list's rows to UI Automation, the history step closes it (Esc) and takes the same product through the drug search by `drug_search` (the DIN of PharmFlow's pick, which is the patient's own product when the agent found it in their history), so it never stops there. Screen reading uses `snapshot` (the whole window tree in ONE cached UIA call; `snap_lists`, `snap_label_edit`, `snap_checkbox`); a DIN search whose list cannot be read takes the top row. New-drug step (only then): F5, `drug_search_ready` (unticks Advanced, clicks 'Search Criteria'), types the DIN of PharmFlow's pick when it is a Kroll product else the name, `pick_drug`/`choose_drug_row` takes the DIN's row (pack that fits the quantity) else Kroll's product name/generic at the same strength, clicks it and presses Enter. Sig and qty: `focus_form_field` clicks the labelled box ('Sig', 'Disp Qty') and replaces its text. "Do it" runs patient, doctor, history, (drug), sig, qty with `auto`, so a box it cannot find stops the run instead of typing into whatever has focus. Speed: Kroll's UIA tree is big, so controls are found with ONE UIA FindAll call (`_find_all_by_id`, `_screen_texts` with a cache request), the fax list is cached for 90 s (`_GRID_CACHE`), and walking control by control is only the fallback; open-fax reports how long each stage took in its message.
3. **Web app** - React + Vite + Tailwind + shadcn (`src/`), Vercel serverless functions (`api/`), Supabase (`supabase/migrations`).

## Hard rules
- The agent is **READ-ONLY** on Kroll: SELECT only, `WITH (NOLOCK)`. Never write to Kroll from SQL.
- Modes: `SHADOW` (read and record only, nothing typed into Kroll) vs `LIVE`. Go LIVE only when qty and sig match >= 99.5% on the Live page.
- `helper/config.ini` holds secrets and is gitignored. Never commit it, never paste keys into chat or docs. Template: `helper/config.ini.example`.
- Patients/doctors are matched against ACTIVE Kroll records only. Patient: DOB (+name, address tie-break), else name + address (family shares addresses, so the name must fit too). Doctor: licence, else name, else clinic phone/fax/postal code (`doc_contact_table`). The OCR prompt reads patient/clinic address, phone and fax for this.
- Faxes stay under "All to do" only while pending: the agent hides a fax (`kroll_state` processed = read/deleted in Kroll, `filled` = an Rx for the matched patient + the fax DIN(s) exists in Kroll since the fax arrived, `rx_filled_since`).
- Per new fax the agent also pushes `kroll_enrich` (doctor by licence/name, DIN candidates, patient's last Rx). DIN: `search_drugs` returns only products with the same ingredient(s), strength and form (no combination products, ER/IR and tablet/capsule must agree, active only); a DIN read from the fax that is not a Kroll product is replaced by Kroll's pick (patient history, else the most dispensed exact match). Patient history is checked through Health Canada's generic too (`generic_name`, stored by the cloud: Crestor -> rosuvastatin): the patient's own product under another brand is picked before any brand-name product the patient never got. When Kroll has nothing under the name, `search_drugs` falls back (choices only, never auto-picked): same ingredient at the fax strength under any brand, Health Canada DPD via `/api/din-lookup` (DPD DINs that Kroll has are exact), then the strengths Kroll does have. The strength field is only one tablet's strength (`clean_strength` / `cleanStrength` ignore dosing text). Only a missing licence (unique doctor by name), an exact DIN pick, a same-drug-same-strength product under another brand (the patient's own previous product, else one dispensed >=5x and >=3x the runner-up) and split-dose lines (learned pairs, e.g. pregabalin 375 mg = 75+300, one Intake line per strength) auto-fill; staff can edit them; sig/qty/refills from Kroll are suggestions only (quantity from a days-supply is a flag, never applied).
- Sigs learn from Kroll (check with `python flow.py --sig-test`; it learns the pharmacy's shorthand `T3T PO QD` = 3 tablets by mouth once daily, the `AT 8 P.M.` time format and its usual spellings): every start and every 4h the agent counts the WHOLE finished-Rx sig history inside SQL (`read_sig_history`: top 8000 distinct sigs used >= 5 times; sigs typed in the last 12 months count 5x, so the style follows how the pharmacy writes TODAY) and `learn_sig_style` sends the spellings plus the ~600 most used exact sigs (`common`) to table `sig_style`; per fax it also sends the sigs used for the matching products (`drug.sigs`, last 24 months else all time). `normalizeSig` (src/lib/sig.ts) reuses the pharmacy's own sig when the meaning is identical (same dose/unit/frequency key: the drug's own sigs first, then `common`), else renders in the learned style, else the standard short form ("1 TAB PO OD"). It only rewords (numbers/frequency carried over), drops month/year durations and the prescriber's note to the pharmacist (shown as flags), and marks anything it can't convert as not confident. Used at Intake, in the review screen preview and when typing into Kroll.
- Learned sig fixes auto-apply only if they are wording/note changes (`sig_fix_is_safe`). Dose, number and frequency changes stay hints. Qty/refill/drug differences are recorded, never applied.
- Cloud is multi-tenant: every row is scoped by `store_id`. Never mix stores.
- Another session/person also pushes to `main`. Always `git pull --rebase origin main` before pushing.

## Running the agent
Auto-update: the agent asks `api/agent-update.js` every ~10 min (config `[Agent] AUTO_UPDATE`, default on). The cloud serves the `helper/flow.py` deployed with the site (so push to `main` = every pharmacy updates itself); the agent checks sha256, py_compile and `--selfcheck`, swaps the file, exits (code 3) and restarts; if the new version does not stay up 3 minutes in 3 starts it restores `flow.prev.py`. The git pre-commit hook (`scripts/bump-versions.py`) raises `AGENT_CODE_VERSION` / the helper `VERSION` automatically when those files change and you did not (the cloud never sends an older version). Vercel env `AGENT_UPDATE_PAUSED` (`all` or store ids) stops updates, `AGENT_UPDATE_ONLY` (store ids) = pilot ring. Several files: the agent sends `mods` (its other .py files) and gets `modules` for the files in `AGENT_MODULES` (api/agent-update.js), written before the self-check and rolled back together (`_restore_modules`); the helper sends every .py it has, accepts any plain module name (`MODULE_NAME`) and tests an update as a whole before swapping it in (`check_files`: new files + copies of every other module in a scratch folder, `--selfcheck` there; a failed start 3 times restores the old files and removes the new ones). Helpers older than 1.5.38 first get the frozen single-file helper in `helper/bridge/` (`BRIDGE_VERSION` in api/agent-update.js; Vercel logs 'helper update check version=...' show who still asks; delete the bridge when none do). A NEW agent_*.py / kroll_*.py file: add its name to `AGENT_MODULES` / `HELPER_FILES` in the same commit (else PCs never get it and the new code fails its self-check). Agents older than 1.4.22 send no `mods` and get no update (update that server by hand once with Update-Server.bat). The workstation helper updates itself the same way (`GET /api/agent-update?app=helper`, no key; serves the files in HELPER_FILES; waits while an autofill is typing; `[Helper] AUTO_UPDATE=false` or Vercel `HELPER_UPDATE_PAUSED=all` stops it).
`helper/flow.py` runs on the Kroll server as the Windows scheduled task "PharmFlow Agent" (SYSTEM, at startup). Only ONE instance may run, a second one double-reports.
Restart: `schtasks /end /tn "PharmFlow Agent"`, `taskkill /F /IM python.exe`, `schtasks /run /tn "PharmFlow Agent"` (one command per line in cmd.exe).
Class/function/CLI/endpoint/route lists are in the auto-generated map at the bottom of this file.

## Cloud side (details)
- `api/sync-queue.js` agent -> cloud (header `x-api-key` = env `AGENT_API_KEY`): rows, heartbeat, shadow_result.
- `api/agent-rx.js` fax OCR (Anthropic) merged with SQL fields; applies learned sig mappings (hit_count >= 2).
- `api/agent-fax.js` inbound faxes (a fax already stored is never read again; re-reading old faxes is switched off to save Anthropic credit): agent reads Kroll Inbound Docs (dbo.Mail MessageType 19 + MailAttachment -> MailAttachmentContent, read-only), cloud OCR classifies prescription vs other, stored in `inbound_faxes`.
  Every page is sent (all attachments, every TIFF/PDF page, max 8, `fax_page_urls`) and read in ONE OCR call; page 1 stays in `page_image_url`, all pages in `ocr.page_image_urls` (+ `page_count`, `pages_read`); `api/queue.js` signs them as `page_image_urls`. Faxes stored before that get their pages via `type: fax_pages` (pictures only, no OCR).
  A fax DIN/brand Health Canada lists as no longer marketed (Lasix) is renamed to its generic (`renameToGeneric`: `drug_name` = Furosemide, `brand_on_fax` / `din_on_fax` kept, DIN cleared) so Kroll searches the patient's history for the generic; open faxes are upgraded in `upgradeDiscontinued` (clears `kroll_enrich` so the agent looks again).
- `api/live.js` data for the Live page (header `x-access-token` = `APP_ACCESS_TOKEN` or `EXTRACT_ACCESS_TOKEN`).
- `api/learn.js`, `server/learning.js` cloud-side learning. Tests: `pnpm test`.
- Tables: agent_sync_queue, inbound_faxes, extraction_feedback, learned_mappings (see `supabase/migrations`).
- Deploy = push to `main` (Vercel auto-builds). Env vars live in Vercel; see `.env.example` and `docs/DEPLOY.md`.

## Frontend conventions
- Tailwind only, shadcn primitives in `src/components/ui`, icons from lucide-react, charts from Recharts. See `AI_RULES.md`.
- Visual system = landing page: colours `pf-paper/sheet/ink/slate/rule/amber` (tailwind.config.ts), square corners, 2px ink borders, hard offset shadows.
  Type helpers in `src/index.css`: `.pf-display` (heavy condensed headings/numbers), `.pf-eyebrow` (mono uppercase labels); `font-data` = IBM Plex Mono.
- Success green is `#1F7A4D`; keep green/red for status, never for brand.
- Checks: `pnpm build` = `pnpm test` (web tests + `scripts/test-helper.mjs`: py_compile and `helper/tests`, stdlib unittest with stand-ins for the Windows-only libraries) + `tsc --noEmit` + `vite build`. Vercel runs it, so a failing test blocks the deploy and the auto-update. Every bug fix adds a test that reproduces it first.

## Keeping this file current
- The AUTO section at the bottom is regenerated by `scripts/update-claude-md.py` at session start and in every commit (git hook). Do not edit it by hand.
- The hand-written sections are yours to maintain: when a change alters a rule, a workflow, a deploy step, an env var, or the visual system, update the matching line in the SAME commit.
- Never put secrets, keys, patient data or temporary values (ports, branch names) in this file.

## Saving tokens when working here
- Each Python file starts with a map of what is in it: read that, then only the function you need (grep its name).
- Ignore `node_modules`, `dist`, `helper/.venv`, `helper/logs`, `*.db` (see `.claude/settings.json`).
- Code graph: a SessionStart hook in `.claude/settings.json` installs graphifyy if missing and runs `graphify update .` (local, no model cost).
  If `graphify-out/GRAPH_REPORT.md` exists, read it first, then use `graphify explain "Learner"` / `graphify path "A" "B"` instead of grepping broadly.
  If it is missing, run `pip install -q graphifyy && graphify update .` yourself. `graphify-out/` is gitignored. Rebuild after big changes with `graphify update .`.

<!-- AUTO:START (generated by scripts/update-claude-md.py - do not edit by hand) -->
## Auto-generated map (kept current by script)

### Agent (server): helper/flow.py + helper/agent_*.py
**flow.py**
- `PharmFlowAgent`: _process_row, _early_ocr, _poll_inbound_faxes, _learn_from_pushed_faxes, _hint_din_from_kroll, _flush_spool, _compare_with_staff, _learn_sig_style, _learn_background, _heartbeat, apply_start_mode, _recheck_incomplete, run_once, run
- functions: main
- CLI flags: `--discover` list DB tables/columns and exit | `--skip-backlog` ignore every row already in the pending table; process only new ones | `--profile` print per-column fill counts (no values) and exit | `--shadow-report` compare shadow decisions with what staff entered; prints go-live verdict | `--schema-report` write schema_report | `--find-images` find which table holds the fax images for recent pending Rx and exit | `--gen-key` print a new random agent API key (put it in config | `--requeue-dead` retry payloads that were parked after failed uploads (PendingRxId >= FROM_ID), then exit | `--learning-report` show what the agent has learned so far (no patient data) and exit | `--inbound-test` list the newest N inbound faxes (Kroll Inbound Docs) and check their images load, then exit | `--match-test` check the newest N prescription faxes against Kroll (patient, drug history, doctor) and print yes/no results only (no names), then exit | `--pending-test` count inbound faxes by processed/pending markers (no patient data) and exit | `--selfcheck` load the code and config, print OK and exit (used to test a downloaded update) | `--sig-test` read every finished Rx sig (counted in SQL), print how many were read, the most common sig patterns (digits as #) and the learned style, then exit (no patient data) | `--drug-test` show how Kroll's drug table names a drug, e | `--split-test` how the pharmacy fills a dose that has no single product (e | `--test` connect, poll once, print counts, exit
**agent_base.py**
- `AgentConfig`
- functions: setup_logging, jsonable
**agent_cloud.py**
- `CloudClient`: push, _sibling, push_rx, push_fax, push_kroll_pending, stored_fax_ids, push_fax_pages, get_open_faxes, push_kroll_filled, get_pushed_faxes, get_recent_fax_scripts, get_unresolved_faxes, push_kroll_patient, push_sig_style, din_lookup, push_kroll_enrich, push_fax_result
- functions: build_payload
**agent_images.py**
- functions: _pdf_first_page, _try_pil_jpeg, _page_images, _jpeg_data_url, fax_page_urls, bytes_to_data_url, _q, _score, _looks_like_image, binary_candidates, _probe, auto_find, native_check, find_image_source, _decode_content, _kroll_native, fetch_image_bytes, attach_page_image
**agent_kroll.py**
- `KrollDB`: _connection_string, _build_query, connect, ensure, fetch_pending, _din8, _resolve_drug_schema, drug_by_id, rx_filled_since, columns, active_clause, doc_contact_table, _traits, _nums, search_drugs, _search_via_generic_or_dpd, _search_via_dpd, _rank_by_use, attach_image, fetch_rx_history, max_rx_id, fetch_rx_by_id, fetch_by_ids, discover, max_pending_id, profile_table, fetch_actual_rx, schema_report, close
- functions: fetch_inbound_faxes, fetch_kroll_pending_ids, load_mail_attachment_bytes
**agent_learning.py**
- `Learner` - Two learning modes sharing one permanent store.: _conn, _init, _meta, _set_meta, _get_rule, _bump_rule, _drop_rule, _keys, _record, learn_from_staff, apply, learn_from_sql, suggest_sig, restore_from_cloud, report
- functions: norm_sig, _sig_risk_tokens, sig_fix_is_safe, field_matches, _norm, shadow_report, read_sig_history, learn_sig_style
**agent_match.py**
- functions: split_patient_name, find_finished_rx, _iso_date, _name_key, name_score, _name_parts_score, _postal, _phone10, addr_score, _pat_extra, _resolve_without_dob, resolve_patient, enrich_fax, _drug_sigs, split_regimen_report, _mg, split_pair_table, dose_splits, clean_strength, _enrich_drug, kroll_match
**agent_store.py**
- `LocalStore` - Tracks the watermark / processed ids and spools failed cloud payloads.: _connect, _init_schema, get_watermark, has_watermark, set_watermark, is_processed, mark_processed, has_learned, mark_learned, fax_done, fax_mark_done, fax_bump, has_early, mark_early, add_incomplete, load_incomplete, drop_incomplete, count_incomplete, record_decision, load_uncompared, mark_compared, load_decisions, spool_payload, has_spooled, requeue_dead, load_spool, delete_spool_item, bump_spool_attempt
- functions: validate_row, _present, core_complete, is_blank_stub, planned_entry
**agent_update.py**
- functions: _ver_tuple, local_module_shas, self_update, _restore_modules, update_guard

### Workstation helper: helper/workstation_helper.py + helper/kroll_*.py
**workstation_helper.py**
- `Settings`
- `KeystrokeUnavailable`
- `ValidationError`
- `WrongWindow`
- `Typist`: press, hotkey, paste, type_text, wait
- functions: _grab, _drop, load_config, _require_backend, _win_api, foreground_window_title, foreground_process_name, foreground_window_info, _title_matches, _find_window, _bring_to_front, _check_window, _new_drug, _kroll_step, _autofill_kroll, _autofill_propelrx, _autofill_winrx, validate_data, _origin_allowed, guard, add_cors, health, index, kroll_open_fax, autofill, _ver_tuple, _sha, check_files, check_update, _restart, update_guard, _update_loop, _run_server, _run_with_tray, main
- CLI flags: `--host` | `--port` | `--no-tray` | `--dry-run` | `--verbose` | `--selfcheck` load the code, print OK and exit (used to test a downloaded update) | `--show-window` wait 5 s, print the title of the window you click into (use it to set WINDOW_KROLL), exit
**kroll_driver.py**
- functions: main
- CLI flags: `--test-first` | `--test-fax`
**kroll_fax.py**
- functions: _dpi_aware, highlighted_rows, thumb_diff, preview_thumb, _wait_preview, select_row, select_row_keys, _texts_of, sort_window_date, close_sort_window, _combo_value, choose_destination, open_fax_as_prescription
**kroll_rx.py**
- functions: pick_from_history, close_profile, rx_window, choose_drug_row, drug_search_ready, pick_drug, focus_form_field, doctor_search_ready
**kroll_screen.py**
- functions: _desktop, kroll_windows, _find_all_by_id, _screen_texts, _walk, patient_hits, comment_dialog_open, profile_screen, read_and_close_comment, profile_open, profile_window, _safe_children, _rows_with_cells, profile_grid, _ct, snapshot, _nodes, _visible, _click_rect, _node_text, snap_label_edit, snap_checkbox, snap_untick, snap_lists, _rows_by, find, wait_for, _text, _grid_rows_fast, _grid_rows, fax_grid, show_kroll, read_fax_rows, _focus_main
**kroll_text.py**
- functions: parse_kroll_dt, digits, sender_number, match_row, count_from_texts, pack_sizes_from_texts, pick_pack, _brand_heads, history_match

### api/ (Vercel functions)
- `api/agent-fax.js` - POST /api/agent-fax   (x-api-key = AGENT_API_KEY)
- `api/agent-rx.js`
- `api/agent-update.js` - GET /api/agent-update?sha=<sha256 of the agent's flow.py>&version=<its version>&store_id=<store>
- `api/daily-report.js` - POST /api/daily-report   { report_id }
- `api/din-lookup.js` - GET /api/din-lookup?name=fluoxetine%2010mg%20capsule&strength=10%20mg
- `api/extract.js` - POST /api/extract
- `api/learn.js` - /api/learn
- `api/live.js` - /api/live — data for the in-app "Live" dashboard (no patient names are ever returned).
- `api/queue.js` - /api/queue — prescriptions synced from Kroll by flow.py (+ OCR when ScriptImage present).
- `api/sync-queue.js` - /api/sync-queue
- `server/` shared logic: agent-common.js, dpd.js, jsonrepair.js, learning.js, sig-safe.js

### Web app routes (src/App.tsx)
`/` -> Landing, `/login` -> Login, `(index)` -> Index, `verify` -> Verify, `verify/:scriptId` -> Verify, `live` -> Live, `inbox` -> Inbox, `queue` -> Queue, `settings` -> Settings, `*` -> NotFound
Components: AppShell, Confidence, ConfidenceField, DocumentViewer, HelperStatus, KrollGuidedDialog, ManualEntryDialog, MedicationCard, PmsSelector, PushDialog, QueueTable, QuickActions, RequireAuth, ScriptWorkspace

### Database and scripts
Supabase migrations (13), newest last: 20261119_learning_loop.sql, 20261121_inbound_faxes.sql, 20261128_kroll_enrich.sql, 20261128_kroll_patient.sql, 20261128_kroll_pending.sql, 20261128_sig_style.sql
package.json scripts: `dev`, `build`, `preview`, `test`
Docs: `docs/DEPLOY.md`, `docs/HELPER_SETUP.md`, `docs/LIVE_DASHBOARD.md`, `docs/SECURITY.md`, `docs/SETUP.md`, `docs/architecture.md`

<!-- AUTO:END -->
