PRAGMA foreign_keys = ON;
CREATE TABLE district_map(district_code INTEGER PRIMARY KEY, area_name TEXT NOT NULL);
CREATE TABLE closeouts(closeout_ref TEXT PRIMARY KEY, district_code INTEGER NOT NULL REFERENCES district_map(district_code), period INTEGER NOT NULL, disposition TEXT NOT NULL);
CREATE TABLE transfers(transfer_ref INTEGER PRIMARY KEY, closeout_ref TEXT NOT NULL REFERENCES closeouts(closeout_ref), amount_euro INTEGER, transfer_period INTEGER NOT NULL, transfer_disposition TEXT NOT NULL);
INSERT INTO district_map VALUES (41,'North'),(57,'South');
INSERT INTO closeouts VALUES
 ('C1',41,2025,'cleared'),('C2',41,2025,'pending'),('C3',41,2024,'cleared'),('C4',57,2025,'cleared');
INSERT INTO transfers VALUES (901,'C1',80,2025,'cleared'),(902,'C1',40,2025,'cleared'),(903,'C2',700,2025,'pending'),(904,'C3',900,2024,'cleared'),(905,'C4',60,2025,'cleared'),(906,'C4',15,2025,'cleared');
