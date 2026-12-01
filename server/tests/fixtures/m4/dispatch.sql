PRAGMA foreign_keys = ON;
CREATE TABLE territories(territory_id INTEGER PRIMARY KEY, sector TEXT NOT NULL);
CREATE TABLE settlements(settlement_id TEXT PRIMARY KEY, territory_id INTEGER NOT NULL REFERENCES territories(territory_id), settlement_year INTEGER NOT NULL, state TEXT NOT NULL);
CREATE TABLE receipts(receipt_id INTEGER PRIMARY KEY, settlement_id TEXT NOT NULL REFERENCES settlements(settlement_id), amount_eur INTEGER, fee_eur INTEGER, record_year INTEGER NOT NULL, record_state TEXT NOT NULL);
CREATE TABLE service_fees(fee_id INTEGER PRIMARY KEY, settlement_id TEXT NOT NULL REFERENCES settlements(settlement_id), amount_eur INTEGER);
INSERT INTO territories VALUES (1,'North'),(2,'South');
INSERT INTO settlements VALUES
 ('S1',1,2025,'cleared'),('S2',1,2025,'pending'),('S3',1,2024,'cleared'),('S4',2,2025,'cleared');
INSERT INTO receipts VALUES (101,'S1',80,8,2025,'cleared'),(102,'S1',40,4,2025,'cleared'),(103,'S2',700,70,2025,'pending'),(104,'S3',900,90,2024,'cleared'),(105,'S4',60,6,2025,'cleared'),(106,'S4',15,1,2025,'cleared');
INSERT INTO service_fees VALUES (1,'S1',2),(2,'S1',3),(3,'S4',4),(4,'S4',5);
