/* Read-only graph of a pipeline spec (internal design notes E6).
 * Top-level steps in rows by depth; a group is one box that lists its steps.
 * `statuses` (key → completed|running|blocked|failed|skipped) colors the boxes
 * of a run. */
import { graphLayout, NODE_APPROVAL, NODE_GROUP } from '../lib/pipelineSpec';
import { pt } from '../lib/pipelinesI18n';

const W = 132;
const H = 46;
const GX = 14;
const GY = 30;
const PAD = 8;

const TYPE_COLOR = { agent: '#818cf8', approval: '#f59e0b', group: '#a78bfa' };
const STATUS_COLOR = {
  completed: '#22c55e', running: '#38bdf8', blocked: '#f59e0b', failed: '#ef4444', skipped: '#9ca3af',
};

export function PipelineGraph({ spec, statuses = null, onSelect }) {
  const layout = graphLayout(spec);
  if (!layout.length) {
    return <p className="text-xs p-3" style={{ color: 'var(--text-muted)' }}>{pt('graphEmpty')}</p>;
  }
  const rows = Math.max(...layout.map(n => n.row)) + 1;
  const cols = Math.max(...layout.map(n => n.col)) + 1;
  const width = PAD * 2 + cols * W + (cols - 1) * GX;
  const height = PAD * 2 + rows * H + (rows - 1) * GY;
  const pos = {};
  for (const n of layout) pos[n.key] = { x: PAD + n.col * (W + GX), y: PAD + n.row * (H + GY) };

  return (
    <svg width={width} height={height} data-testid="pipeline-graph" role="img" aria-label={pt('graph')}>
      <defs>
        <marker id="pl-arrow" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M0,0 L8,4 L0,8 z" fill="var(--text-muted)" />
        </marker>
      </defs>
      {layout.flatMap(n => n.deps.map(d => {
        const a = pos[d];
        const b = pos[n.key];
        if (!a || !b) return null;
        const x1 = a.x + W / 2;
        const y1 = a.y + H;
        const x2 = b.x + W / 2;
        const y2 = b.y;
        const my = (y1 + y2) / 2;
        return (
          <path key={`${d}->${n.key}`} d={`M${x1},${y1} C${x1},${my} ${x2},${my} ${x2},${y2 - 2}`}
            fill="none" stroke="var(--text-muted)" strokeWidth="1" markerEnd="url(#pl-arrow)" opacity="0.7" />
        );
      }))}
      {layout.map(n => {
        const { x, y } = pos[n.key];
        const status = statuses?.[n.key];
        const stroke = status ? STATUS_COLOR[status] || 'var(--border)' : TYPE_COLOR[n.type] || 'var(--border)';
        const children = n.type === NODE_GROUP ? (n.node.nodes || []).map(c => c.key).join(' → ') : '';
        const sub = n.type === NODE_GROUP
          ? `× ${children || '…'}`
          : n.type === NODE_APPROVAL ? pt('typeApproval').toLowerCase() : (n.node.role || '');
        return (
          <g key={n.key} transform={`translate(${x},${y})`} style={{ cursor: onSelect ? 'pointer' : 'default' }}
            onClick={() => onSelect?.(n.key)} data-testid={`pipeline-graph-node-${n.key}`}
            data-status={status || ''}>
            <rect width={W} height={H} rx="8" fill="var(--bg-card)" stroke={stroke}
              strokeWidth={status ? 2 : 1} strokeDasharray={n.type === NODE_GROUP ? '4 3' : undefined} />
            <text x="10" y="19" fontSize="12" fontFamily="ui-monospace, monospace" fill="var(--text-primary)">
              {truncate(n.key, 17)}
            </text>
            <text x="10" y="35" fontSize="10" fill="var(--text-muted)">{truncate(sub, 22)}</text>
          </g>
        );
      })}
    </svg>
  );
}

function truncate(s, n) {
  const text = String(s || '');
  return text.length > n ? `${text.slice(0, n - 1)}…` : text;
}
