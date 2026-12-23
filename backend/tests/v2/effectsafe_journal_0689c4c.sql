-- A journal file written by effectsafe at commit 0689c4c (three operations: a lost reply, a lost reply on a key
-- with a declared lifetime, and the word PAID, which that version recorded as FAILED). Test data only.
-- The keys are ids the library made up for this file. They stand in two parts because scanners take the shape for a real key.
BEGIN TRANSACTION;
CREATE TABLE attempts(attempt_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, seq INTEGER NOT NULL,
                bytes_digest TEXT NOT NULL, dispatched_at TEXT NOT NULL);
INSERT INTO "attempts" VALUES('attempt-abc801e382da4fcaa0aca45bb9924a64','lost',1,'02a36b66ed9c1ab18a7e1f37a09bd728a911a48a68b5aa122a53ecb6269420e3','2026-12-22T02:24:59.407910+00:00');
INSERT INTO "attempts" VALUES('attempt-4546300881424474849d0d19f529cd6a','expiring',1,'2531fed688393707cee85811a5eaeda86b8e55432332a0f7e7d3f70c62dc4f67','2026-12-22T02:24:59.410057+00:00');
INSERT INTO "attempts" VALUES('attempt-aa63ceb801904262a00e9144a9c3e665','words',1,'a0a6fbfc2f2794c25cf6b5a4ecfdd7556cdba821035c9a44c74e3e8036ec4eb5','2026-12-22T02:24:59.412858+00:00');
CREATE TABLE deliveries(delivery_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE, evidence TEXT NOT NULL,
                received_at TEXT NOT NULL);
INSERT INTO "deliveries" VALUES('delivery-f1e26a8e3f334defa23c3d1a1f7d58b5','attempt-abc801e382da4fcaa0aca45bb9924a64','{"transport":"timeout","status":null,"receipt_id":null,"error_code":null,"proves_no_effect":false}','2026-12-22T02:24:59.408386+00:00');
INSERT INTO "deliveries" VALUES('delivery-852a80af9653439ab40b9110eec3e8bd','attempt-4546300881424474849d0d19f529cd6a','{"transport":"timeout","status":null,"receipt_id":null,"error_code":null,"proves_no_effect":false}','2026-12-22T02:24:59.411441+00:00');
INSERT INTO "deliveries" VALUES('delivery-796389eeab334e4da585d0f67545a86a','attempt-aa63ceb801904262a00e9144a9c3e665','{"transport":"ok","status":"PAID","receipt_id":"r-1","error_code":null,"proves_no_effect":false}','2026-12-22T02:24:59.414053+00:00');
CREATE TABLE observations(observation_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL,
                source_attempt_id TEXT, evidence TEXT NOT NULL, received_at TEXT NOT NULL);
CREATE TABLE operations(operation_id TEXT PRIMARY KEY, action TEXT NOT NULL, scope TEXT NOT NULL,
                intent_hash TEXT NOT NULL, key TEXT, original_bytes TEXT NOT NULL, contract TEXT NOT NULL, state TEXT NOT NULL,
                prepared_at TEXT NOT NULL);
INSERT INTO "operations" VALUES('lost','charge','account-1','67e8e16aca41ade28d153d27f3c8b5ef455da6f42acbe8ebfaa4b36c183630fd','key-'||'a22e653d1f1fa7524d6394aed7e3ce49','{"cents":500,"for":"lost"}','{"name":"charge","kind":"write","identity_scope":"client_key","key_placement":"header","key_retention_seconds":null,"mismatch_behavior":"replay","commit_boundary":"unknown","status_lookup":null,"pending_states":["PENDING"],"terminal_states":["FAILED","SUCCEEDED"],"errors_proving_no_effect":[],"retry_safe_errors":[]}','{"outcome":"UNKNOWN","attempts":1,"in_flight":0,"unresolved":1,"receipt_id":null,"last_status":null,"history":["dispatched","timeout:"]}','2026-12-22T02:24:59.405868+00:00');
INSERT INTO "operations" VALUES('expiring','charge','account-1','f8ce2209e9b56391e0d9b62d2cb76dafd36b22068794cdf7335f0167ae862d78','key-'||'bd87a17edd43ff08a4fea042b72116b1','{"cents":500,"for":"expiring"}','{"name":"charge","kind":"write","identity_scope":"client_key","key_placement":"header","key_retention_seconds":3600,"mismatch_behavior":"replay","commit_boundary":"unknown","status_lookup":null,"pending_states":["PENDING"],"terminal_states":["FAILED","SUCCEEDED"],"errors_proving_no_effect":[],"retry_safe_errors":[]}','{"outcome":"UNKNOWN","attempts":1,"in_flight":0,"unresolved":1,"receipt_id":null,"last_status":null,"history":["dispatched","timeout:"]}','2026-12-22T02:24:59.409340+00:00');
INSERT INTO "operations" VALUES('words','charge','account-1','b8f5591755dc5484d65247bd536986e36b22fdef74a6ff7e4e3f1bb89a902f4e','key-'||'01eae0c29920c456f30a995fa9a6fb7e','{"cents":500,"for":"words"}','{"name":"charge","kind":"write","identity_scope":"client_key","key_placement":"header","key_retention_seconds":null,"mismatch_behavior":"replay","commit_boundary":"unknown","status_lookup":null,"pending_states":["PENDING"],"terminal_states":["PAID"],"errors_proving_no_effect":[],"retry_safe_errors":[]}','{"outcome":"FAILED","attempts":1,"in_flight":0,"unresolved":0,"receipt_id":"r-1","last_status":"PAID","history":["dispatched","terminal:FAILED"]}','2026-12-22T02:24:59.412326+00:00');
CREATE TRIGGER no_update_attempts BEFORE UPDATE ON attempts BEGIN SELECT RAISE(ABORT,'append-only journal'); END;
CREATE TRIGGER no_delete_attempts BEFORE DELETE ON attempts BEGIN SELECT RAISE(ABORT,'append-only journal'); END;
CREATE TRIGGER no_update_deliveries BEFORE UPDATE ON deliveries BEGIN SELECT RAISE(ABORT,'append-only journal'); END;
CREATE TRIGGER no_delete_deliveries BEFORE DELETE ON deliveries BEGIN SELECT RAISE(ABORT,'append-only journal'); END;
CREATE TRIGGER no_update_observations BEFORE UPDATE ON observations BEGIN SELECT RAISE(ABORT,'append-only journal'); END;
CREATE TRIGGER no_delete_observations BEFORE DELETE ON observations BEGIN SELECT RAISE(ABORT,'append-only journal'); END;
COMMIT;
