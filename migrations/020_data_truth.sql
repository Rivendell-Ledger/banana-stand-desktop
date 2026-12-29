-- 020: data truth (P0) — the effective date, account identity, category groups
--
-- 1. THE EFFECTIVE DATE. Plaid's `date` is the posted date; its `authorized_date` is
--    the date the household actually recognises the charge, and every aggregator
--    buckets by that one. `authorized_on` stores it (nullable: manual rows and CSV
--    imports have no authorisation) and the effective date is
--    COALESCE(authorized_on, posted_on) — the one expression every report, budget,
--    sort and date filter reads (`spend.EFFECTIVE`). Backfilling it needs Plaid, so
--    it is a repair command (`python -m app.repair --authorized-on --apply`), never
--    a migration.
ALTER TABLE transactions ADD COLUMN authorized_on TEXT;
CREATE INDEX IF NOT EXISTS idx_txn_authorized ON transactions(household_id, authorized_on);

-- 2. ACCOUNT IDENTITY. One display name the human controls; the provider's name
--    stays in `name` and is printed as the subtitle.
ALTER TABLE accounts ADD COLUMN display_name TEXT;

-- Owner: 0 means Shared, 1/2 are the two people. Every existing row carries the
-- column's schema default of 1, which was never a human choice — so it reads as
-- Shared, the way an aggregator shows a joint account. Picking a person on the
-- account page writes 1 or 2 from then on. (The retirement engine already reads a
-- 0 as person 1, so no RMD changes.)
UPDATE accounts SET owner_person = 0 WHERE owner_person = 1;

-- 3. CATEGORY GROUPS. One optional group per category (archived categories keep
--    theirs) plus the ordered list, so a picker can print "Food & Dining" above the
--    category without renaming anything.
ALTER TABLE categories ADD COLUMN group_name TEXT;

CREATE TABLE IF NOT EXISTS category_groups (
    id           INTEGER PRIMARY KEY,
    household_id INTEGER NOT NULL REFERENCES households(id) ON DELETE CASCADE,
    name         TEXT    NOT NULL,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (household_id, name)
);

-- 4. SEED. Monarch's fifteen groups, then every existing category into one of them.
--    Idempotent by construction: groups get INSERT OR IGNORE and a category's group is
--    only written while it is NULL, so a household's own choice is never overwritten.
--    No category is renamed, no transaction is re-filed, no rule is touched.
INSERT OR IGNORE INTO category_groups(household_id, name, sort_order)
SELECT h.id, g.name, g.sort_order
  FROM households h
 CROSS JOIN (SELECT column1 AS name, column2 AS sort_order FROM (VALUES
      ('Income', 0),
      ('Gifts & Donations', 1),
      ('Auto & Transport', 2),
      ('Housing', 3),
      ('Bills & Utilities', 4),
      ('Food & Dining', 5),
      ('Travel & Lifestyle', 6),
      ('Shopping', 7),
      ('Children', 8),
      ('Education', 9),
      ('Health & Wellness', 10),
      ('Financial', 11),
      ('Other', 12),
      ('Business', 13),
      ('Transfers', 14)
  )) AS g;

UPDATE categories
   SET group_name = CASE lower(trim(name))
         WHEN 'activities' THEN 'Children'
         WHEN 'auto' THEN 'Auto & Transport'
         WHEN 'auto maintenance' THEN 'Auto & Transport'
         WHEN 'business income' THEN 'Income'
         WHEN 'charity' THEN 'Gifts & Donations'
         WHEN 'childcare' THEN 'Children'
         WHEN 'christmas' THEN 'Gifts & Donations'
         WHEN 'clothing' THEN 'Shopping'
         WHEN 'coffee' THEN 'Food & Dining'
         WHEN 'dining out' THEN 'Food & Dining'
         WHEN 'education' THEN 'Education'
         WHEN 'electric, water, trash' THEN 'Bills & Utilities'
         WHEN 'electronics' THEN 'Shopping'
         WHEN 'entertainment' THEN 'Travel & Lifestyle'
         WHEN 'fees & interest' THEN 'Financial'
         WHEN 'financial' THEN 'Financial'
         WHEN 'fitness' THEN 'Health & Wellness'
         WHEN 'food' THEN 'Food & Dining'
         WHEN 'gas' THEN 'Auto & Transport'
         WHEN 'gift' THEN 'Gifts & Donations'
         WHEN 'gifts' THEN 'Gifts & Donations'
         WHEN 'golf' THEN 'Travel & Lifestyle'
         WHEN 'groceries' THEN 'Food & Dining'
         WHEN 'health' THEN 'Health & Wellness'
         WHEN 'hobbies' THEN 'Travel & Lifestyle'
         WHEN 'home improvement' THEN 'Housing'
         WHEN 'home maintenance' THEN 'Housing'
         WHEN 'homeschool' THEN 'Education'
         WHEN 'household' THEN 'Shopping'
         WHEN 'housing' THEN 'Housing'
         WHEN 'income' THEN 'Income'
         WHEN 'insurance' THEN 'Financial'
         WHEN 'interest & dividends' THEN 'Income'
         WHEN 'internet' THEN 'Bills & Utilities'
         WHEN 'kids' THEN 'Children'
         WHEN 'kids'' activities' THEN 'Children'
         WHEN 'loan repayment' THEN 'Financial'
         WHEN 'medical' THEN 'Health & Wellness'
         WHEN 'mortgage' THEN 'Housing'
         WHEN 'natural gas' THEN 'Bills & Utilities'
         WHEN 'other' THEN 'Other'
         WHEN 'other income' THEN 'Income'
         WHEN 'parking & tolls' THEN 'Auto & Transport'
         WHEN 'paycheck' THEN 'Income'
         WHEN 'personal care' THEN 'Health & Wellness'
         WHEN 'pets' THEN 'Other'
         WHEN 'pharmacy' THEN 'Health & Wellness'
         WHEN 'phone' THEN 'Bills & Utilities'
         WHEN 'public transit' THEN 'Auto & Transport'
         WHEN 'rent' THEN 'Housing'
         WHEN 'rent / mortgage' THEN 'Housing'
         WHEN 'restaurants & bars' THEN 'Food & Dining'
         WHEN 'school' THEN 'Education'
         WHEN 'shopping' THEN 'Shopping'
         WHEN 'ss benefits' THEN 'Income'
         WHEN 'subscriptions' THEN 'Bills & Utilities'
         WHEN 'tax refund' THEN 'Income'
         WHEN 'taxes' THEN 'Financial'
         WHEN 'taxi & ride shares' THEN 'Auto & Transport'
         WHEN 'transfer' THEN 'Transfers'
         WHEN 'transport' THEN 'Auto & Transport'
         WHEN 'travel' THEN 'Travel & Lifestyle'
         WHEN 'uncategorized' THEN 'Other'
         WHEN 'utilities' THEN 'Bills & Utilities'
         ELSE CASE kind WHEN 'income' THEN 'Income' WHEN 'transfer' THEN 'Transfers' ELSE 'Other' END
       END
 WHERE group_name IS NULL;
