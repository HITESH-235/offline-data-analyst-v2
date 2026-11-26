CREATE TABLE contracts(ref INTEGER PRIMARY KEY, district TEXT, quoted REAL, signed TEXT);
CREATE TABLE deposits(id INTEGER PRIMARY KEY, contract INTEGER REFERENCES contracts(ref), accepted REAL, lodged TEXT);
INSERT INTO contracts VALUES (1,'A',100,'2025-01-03'), (2,'B',130,'2025-01-03'), (3,'B',40,'2025-01-03');
INSERT INTO deposits VALUES (1,1,30,'2025-02-01'), (2,1,30,'2025-02-01'), (3,2,25,'2025-02-01'), (4,2,10,'2024-02-01');
