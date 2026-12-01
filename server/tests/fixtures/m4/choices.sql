CREATE TABLE invoices(invoice_ref TEXT PRIMARY KEY, gross_value REAL NOT NULL, net_value REAL NOT NULL, freight_units INTEGER NOT NULL);
INSERT INTO invoices VALUES ('I-A',50,30,2),('I-B',40,25,3);
