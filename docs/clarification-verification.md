# Clarification verification

From the backend environment, run the focused offline tests.

```sh
cd server
python -m unittest discover -s tests -p test_measure_clarification.py
python -m unittest discover -s tests -p test_request_deadline.py
```

The browser test uses real V2 endpoints, synthetic data, and supplied model responses. Start the fixture API on port 8000 from `server/` in an empty disposable directory.

```sh
fixture_root=$(mktemp -d)
PYTHONPATH=. CLARIFICATION_TEST_ROOT="$fixture_root" python tests/clarification_dashboard.py
```

Start the frontend with the matching API URL from `client/`.

```sh
npm test
npm run build
VITE_API_URL=http://127.0.0.1:8000/api/v1 npm run dev -- --host 127.0.0.1
```

Open a separate Chrome or Chromium instance with an empty profile and remote debugging enabled. Use the browser executable installed on the machine.

```sh
chrome --headless --remote-debugging-port=19229 --user-data-dir="$(mktemp -d)" about:blank
```

Run the browser test from the repository root, substituting the API fixture directory.

```sh
node client/tests/clarification.dashboard.mjs "$fixture_root" \
  http://127.0.0.1:5173 http://127.0.0.1:8000/api/v1 http://127.0.0.1:19229
```

The runner reloads each pending clarification, double-clicks a choice, checks the rendered table against independent SQLite results, and reopens the only saved report. It checks the documented unit in the saved data, table header, and chart hover across joined SQLite and flat-file reports. The no-chart case checks that the table remains available without chart controls. Reported latency runs from the click until Open result becomes available. The request diagnostics separately report backend elapsed time and zero model calls on selection.
