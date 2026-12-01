PRAGMA foreign_keys = ON;
CREATE TABLE regions(region_code TEXT PRIMARY KEY, region_name TEXT NOT NULL);
CREATE TABLE production_runs(run_code TEXT PRIMARY KEY, region_code TEXT NOT NULL REFERENCES regions(region_code), run_year INTEGER NOT NULL, finalized INTEGER NOT NULL);
CREATE TABLE readings(reading_key INTEGER PRIMARY KEY, run_code TEXT NOT NULL REFERENCES production_runs(run_code), classification TEXT NOT NULL, mass_kg REAL, reading_year INTEGER NOT NULL, run_finalized INTEGER NOT NULL);
CREATE TABLE inspection_notes(note_key INTEGER PRIMARY KEY, run_code TEXT NOT NULL REFERENCES production_runs(run_code), note TEXT NOT NULL);
INSERT INTO regions VALUES ('R-N','North'),('R-S','South');
INSERT INTO production_runs VALUES
 ('P1','R-N',2025,1),('P2','R-N',2025,0),('P3','R-S',2025,1),('P4','R-S',2024,1);
INSERT INTO readings VALUES
 (201,'P1','commercial',12.5,2025,1),(202,'P1','commercial',12.5,2025,1),(203,'P1','off_spec',100,2025,1),
 (204,'P2','commercial',80,2025,0),(205,'P3','commercial',7.5,2025,1),(206,'P3','commercial',2.5,2025,1),
 (207,'P3','commercial',NULL,2025,1),(208,'P4','commercial',500,2024,1);
INSERT INTO inspection_notes VALUES (1,'P1','a'),(2,'P1','b'),(3,'P3','c'),(4,'P3','d');
