import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { CHART_NAMES, CALENDAR_SERIES_PAGE_SIZE, inspectResult, rankRows, makeChart, unitFor, escapePlotText } from './charts/chartModel';
import { loadPlotly } from './charts/plotly';
import { useTheme } from '../../theme/ThemeContext';
import { applyPlotTheme, readChartPalette } from '../../theme/chartTheme';

function wrapLabel(text, length = 22) {
  const words = String(text).split(/\s+/), lines = [''];
  for (const word of words) {
    const chunks = word.match(new RegExp(`.{1,${length}}`, 'gu')) || [''];
    for (const chunk of chunks) {
      const last = lines.length - 1;
      if (lines[last].length + chunk.length + 1 > length && lines[last]) lines.push(chunk);
      else lines[last] += (lines[last] ? ' ' : '') + chunk;
    }
  }
  return lines.map(escapePlotText).join('<br>');
}
function Plot({ chart, active, unit }) {
  const { resolved } = useTheme();
  const host = useRef(null);
  const redraw = useRef(null);
  const view = useRef({ chart: null, revision: 0 });
  if (view.current.chart !== chart) view.current = { chart, revision: view.current.revision + 1 };
  const [error, setError] = useState('');
  const [ready, setReady] = useState(false);
  const [focused, setFocused] = useState(0);
  const description = useId();
  useEffect(() => {
    if (!active) return;
    let disposed = false;
    let observer;
    const node = host.current;
    setReady(false); setError(''); setFocused(0);
    loadPlotly().then(async Plotly => {
      if (disposed) return;
      const draw = () => {
        const width = node.clientWidth;
        if (!width || disposed) return;
        const narrow = width < 500;
        const isBar = chart.type === 'bar';
        const labels = chart.rows?.map(row => wrapLabel(row.label, narrow ? 16 : 24));
        const rowHeight = isBar ? Math.max(34, ...labels.map(label => label.split('<br>').length * 14 + 12)) : 0;
        const axis = { showgrid: true, gridcolor: '#E4E4DC', zeroline: true, zerolinecolor: '#52616A', zerolinewidth: 1, automargin: true, tickfont: { size: 11 }, fixedrange: true };
        const layout = {
          width, height: isBar ? Math.max(300, rowHeight * chart.rows.length + 95) : 370,
          paper_bgcolor: '#FFFFFF', plot_bgcolor: '#FFFFFF', font: { family: 'system-ui, sans-serif', color: '#14212B', size: 12 },
          margin: { l: isBar ? (narrow ? 125 : 175) : 60, r: chart.type === 'heatmap' ? 65 : 24, t: 20, b: 65 },
          showlegend: Boolean(chart.grouped || chart.calendar && chart.traces.length > 1), legend:{orientation:'h'}, hovermode: 'closest', dragmode: false, bargap: .32,
          xaxis: { ...axis, title: { text: escapePlotText(chart.xLabel === unit ? unit : `${chart.xLabel}${unit && ['bar', 'histogram'].includes(chart.type) ? ` (${unit})` : ''}`), standoff: 12 },
            ...(isBar ? { rangemode: 'tozero', tickformat: '~s', nticks: narrow ? 4 : 6 } : {}),
            ...(chart.type === 'line' ? chart.calendar ? {type:'category',categoryorder:'array',categoryarray:chart.traces[0].x} : { type: 'date', nticks: narrow ? 4 : 7 } : {}) },
          yaxis: { ...axis, title: { text: isBar ? '' : escapePlotText(`${chart.yLabel}${unit && ['line','scatter','box'].includes(chart.type) && unit !== chart.yLabel ? ` (${unit})` : ''}`), standoff: 10 },
            ...(isBar ? { tickmode: 'array', tickvals: chart.rows.map((_, i) => i), ticktext: labels, autorange: 'reversed', showgrid: false, zeroline: false } : {}),
            ...(chart.type === 'histogram' ? { rangemode: 'tozero', tickformat: ',d', nticks: 6 } : {}) },
        };
        if (chart.type === 'heatmap') {
          layout.xaxis.categoryorder = 'array';
          layout.xaxis.categoryarray = chart.traces[0].x;
          layout.yaxis.categoryorder = 'array';
          layout.yaxis.categoryarray = chart.traces[0].y;
          layout.yaxis.autorange = 'reversed';
        }
        const themed = applyPlotTheme({ data: chart.traces, layout }, readChartPalette(), { managed: true, revision: view.current.revision });
        return Plotly.react(node, themed.data, themed.layout, { displayModeBar: false, responsive: false, scrollZoom: false, displaylogo: false });
      };
      redraw.current = draw;
      await draw();
      if (disposed) return;
      setReady(true);
      observer = new ResizeObserver(() => { draw()?.catch(() => setError('Could not resize this chart. Table is still available.')); });
      observer.observe(node);
    }).catch(err => { if (!disposed) setError(err.message); });
    return () => { disposed = true; observer?.disconnect(); redraw.current = null; };
  }, [chart, active, unit]);
  useEffect(() => { redraw.current?.()?.catch(() => setError('Could not update chart appearance. Table is still available.')); }, [resolved]);
  useEffect(() => { const node = host.current; return () => { if (window.Plotly && node) window.Plotly.purge(node); }; }, []);
  return <>
    {error && <p role="alert">{error}</p>}
    {!ready && !error && <p role="status">Loading chart…</p>}
    <div className="chart-keyboard" tabIndex={0} role="group" aria-label={`${chart.title}. Use left and right arrow keys to inspect values.`} aria-describedby={description}
      onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        setFocused(value => event.key === 'Home' ? 0 : event.key === 'End' ? chart.details.length - 1 : Math.max(0, Math.min(chart.details.length - 1, value + (event.key === 'ArrowRight' ? 1 : -1))));
      }}>
      <div ref={host} className="plotly-result" aria-hidden="true" />
    </div>
    <div className="chart-detail" id={description}>
      <span className="chart-detail-hint">Hover for values · Focus chart and use ← → to inspect</span>
      <span role="status" aria-live="polite">{chart.details[focused]}{unit ? ` · ${unit}` : ''}</span>
    </div>
  </>;
}

function ChartExplorer({ result, snapshot, active, model }) {
  const requested=snapshot.chartSpec;
  const requestedPair=requested && model.choices[requested.chart_type]?.find(p=>p.x===requested.x && (p.y===requested.y || !p.y));
  const [type, setType] = useState(requestedPair?requested.chart_type:model.preferred);
  const [fields, setFields] = useState(requestedPair || model.initial);
  const [limit, setLimit] = useState(snapshot.chartScope?.top_n || 10);
  const [seriesPage, setSeriesPage] = useState(0);
  const seriesCount = model.calendar?.categorySeries?.length ?? 0;
  const { x, y } = fields;
  // Top N only slices this cached ranking; table sorting and pagination never enter it.
  const rankingCache=useRef(null);
  const ranking = useMemo(() => {
    const cached=rankingCache.current;
    if (cached?.data===model.data && cached.x===x && cached.y===y) return cached.rows;
    if (!active || type!=='bar' || !x || !y) return [];
    const rows=rankRows(model.data,x,y);
    rankingCache.current={data:model.data,x,y,rows};
    return rows;
  }, [model.data,type,x,y,active]);
  const barLimits = [5,10,20].filter(n => n <= ranking.length);
  if (ranking.length && !barLimits.includes(ranking.length)) barLimits.push(ranking.length);
  const chartLimit = barLimits.includes(limit) ? limit : Math.min(limit, ranking.length);
  const chart = useMemo(() => makeChart(model, type, x, y, ranking, chartLimit, seriesPage), [model, type, x, y, ranking, chartLimit, seriesPage]);
  const pairs = model.choices[type] || [];
  const xs = [...new Set(pairs.map(pair => pair.x))];
  const ys = [...new Set(pairs.filter(pair => !x || pair.x === x).map(pair => pair.y))];
  const rawUnit = unitFor(result, type === 'histogram' ? x : y);
  const unit = rawUnit && (type === 'histogram' ? x : y).includes(rawUnit) ? '' : rawUnit;
  const changeType = value => {
    setType(value);
    const options = model.choices[value];
    const previous = options.find(pair => pair.x === x && pair.y === y);
    setFields(previous || (options.length === 1 ? options[0] : { x: '', y: '' }));
  };
  if (!model.types.length) return <p className="chart-notice">Chart unavailable. {model.data.length ? `There is no supported combination of non-ID fields.${model.aggregated ? ' Aggregated values cannot supply a raw distribution.' : ' Confirm raw observations below only if these rows are individual records.'}` : 'This result has no observations.'} Table remains available.</p>;
  return <>
    <div className="result-chart-controls">
      <label>Chart type<select className="input-text" value={type} onChange={event => changeType(event.target.value)}>{model.types.map(value => <option key={value} value={value}>{CHART_NAMES[value]}</option>)}</select></label>
      {type !== 'heatmap' && <label>{type === 'line' ? 'Date / time' : type === 'histogram' ? 'Measure' : ['bar','box'].includes(type) ? 'Category' : 'X measure'}
        <select className="input-text" title={x || "Choose a field"} value={x} onChange={event => { const nextX = event.target.value; const eligible = pairs.filter(pair => pair.x === nextX); setFields({ x: nextX, y: eligible.some(pair => pair.y === y) ? y : eligible.length === 1 ? eligible[0].y : '' }); }}>
          <option value="">Choose a field</option>{xs.map(value => <option key={value}>{value}</option>)}
        </select></label>}
      {!['heatmap','histogram'].includes(type) && <label>{type === 'scatter' ? 'Y measure' : 'Numeric measure'}<select className="input-text" title={y || "Choose a field"} value={y} onChange={event => setFields({ x, y: event.target.value })}>
        <option value="">Choose a field</option>{ys.map(value => <option key={value}>{value}</option>)}
      </select></label>}
      {type === 'bar' && barLimits.length > 1 && <label>Show<select className="input-text" value={chartLimit} onChange={event => setLimit(Number(event.target.value))}>{barLimits.map(n => <option key={n} value={n}>{n === ranking.length && n < 20 ? `All ${n}` : `Top ${n}`}</option>)}</select></label>}
      {seriesCount > CALENDAR_SERIES_PAGE_SIZE && <label>Category series
        <select className="input-text" value={seriesPage} onChange={event => setSeriesPage(Number(event.target.value))}>
          {Array.from({ length: Math.ceil(seriesCount / CALENDAR_SERIES_PAGE_SIZE) }, (_, page) => {
            const start = page * CALENDAR_SERIES_PAGE_SIZE;
            return <option key={page} value={page}>{start + 1}–{Math.min(start + CALENDAR_SERIES_PAGE_SIZE, seriesCount)} of {seriesCount}</option>;
          })}
        </select>
      </label>}
    </div>
    <details className="chart-guidance"><summary>Chart guidance</summary><p>Default: {CHART_NAMES[model.preferred]}. {model.reason}{type !== model.preferred ? ` You selected ${CHART_NAMES[type].toLowerCase()}.` : ''}</p></details>
    {!chart ? <p className="chart-notice">Several fields could fit. Choose the fields you want to compare.</p> : <>
      <h3 className="chart-title">{chart.title}</h3>
      <Plot chart={chart} active={active} unit={unit === y || unit === x ? '' : unit} />
      {chart.grouped && !chart.hasValues && <p className="chart-notice">The displayed categories have no usable values.</p>}
      {chart.omitted > 0 && <p className="chart-notice">{chart.omitted.toLocaleString()} rows without usable values in the selected fields were omitted.</p>}
      {type === 'bar' && <p className="chart-footnote">Ranked across the full result. Zero baseline; no categories combined.</p>}
      {type === 'line' && <p className="chart-footnote">{chart?.grouped ? result.verification?.empty_period_policy : chart?.calendar ? 'Calendar periods in chronological order. Empty periods have zero sum/count; comparison years share the same metric and period boundaries.' : 'All usable dates, ordered chronologically. Missing values are omitted; no dates are filled in.'}</p>}
      {type === 'box' && <p className="chart-footnote">Linear-interpolated quartiles; whiskers stop at observations within 1.5 × IQR. Dots show outliers.</p>}
    </>}
  </>;
}
export default function ResultChart({ result, snapshot = {}, active = true }) {
  const [meaning, setMeaning] = useState('');
  const model = useMemo(() => inspectResult(result, snapshot.calculation, snapshot.question, meaning), [result, snapshot.calculation, snapshot.question, meaning]);
  return <section className="result-chart" aria-label="Result chart exploration">
    <ChartExplorer key={meaning} result={result} snapshot={snapshot} active={active} model={model} />
    {model.ids.length > 0 && <p className="chart-footnote">Identifier fields excluded: {model.ids.join(', ')}.</p>}
    {model.duplicateCategories && <p className="chart-footnote">Repeated categories cannot be ranked without a grouping calculation; rows have not been combined.</p>}
    {!model.aggregated && model.data.length > 0 && <label className="chart-meaning">What do these rows represent?<select className="input-text" value={meaning} onChange={event => setMeaning(event.target.value)}>
      <option value="">{model.raw ? 'Raw observations (from analysis)' : 'Not specified'}</option><option value="raw">Raw individual observations</option><option value="summary">Summarized values</option>
    </select><span>Distribution and box charts require raw observations.</span></label>}
  </section>;
}
