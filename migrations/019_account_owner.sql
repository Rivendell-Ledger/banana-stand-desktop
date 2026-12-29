-- Unified migration 019 (the desktop tree had numbered this 020; the alias map covers it).
-- Whose account this is, for the retirement projection: 1 = person 1, 2 = person 2.
-- An IRA belongs to a person, and that person's birth year decides the RMD start age.
-- Existing rows default to person 1, which is the behaviour before this column existed.
ALTER TABLE accounts ADD COLUMN owner_person INTEGER NOT NULL DEFAULT 1;
