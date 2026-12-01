PRAGMA foreign_keys = OFF;
CREATE TABLE areas(area_id INTEGER PRIMARY KEY, area_name TEXT NOT NULL);
CREATE TABLE events(event_id INTEGER PRIMARY KEY, area_id INTEGER REFERENCES areas(area_id), amount INTEGER NOT NULL);
INSERT INTO areas VALUES (1,'North');
INSERT INTO events VALUES (1,1,4),(2,NULL,5),(3,99,6);
