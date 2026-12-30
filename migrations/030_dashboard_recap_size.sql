-- 030_dashboard_recap_size.sql — 2.0.4: the recap card is two-thirds wide and Retirement
-- sits on its row.
--
-- The shape change itself is done in `dashboard.load_layout`, which can read the JSON and
-- reorder it safely; this column is only the marker that says a row has already been
-- normalised. Existing rows start at 0 and are normalised on their first load (then set to
-- 1), so a household that resizes either card afterwards keeps that choice. Every other
-- card's size, hidden flag and position is left exactly as it was.
ALTER TABLE dashboard_layout ADD COLUMN norm_version INTEGER NOT NULL DEFAULT 0;
