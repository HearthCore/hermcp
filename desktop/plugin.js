import { Button, host, ROUTES_AREA, SIDEBAR_NAV_AREA, useValue } from '@hermes/plugin-sdk';
import { useEffect, useState } from 'react';
import { jsx, jsxs } from 'react/jsx-runtime';

const path = '/hermcp-ledger';
const owner = host.state.focusedSessionOwner;
const messages = {
  loading: 'Checking standalone Ledger…',
  denied: 'This profile or WebApp session is not permitted to read Ledger status.',
  unpublished: 'No standalone Ledger is currently published.',
  unavailable: 'Ledger status is unavailable.'
};

async function readPreview(rest, stillCurrent) {
  const options = { method: 'GET', timeoutMs: 5000 };
  try {
    // ctx.rest resolves the focused owner at each call. Never fall back to the
    // ambient profile or continue the two reads across an owner change.
    if (!stillCurrent()) return;
    const info = await rest('/ledger', options);
    if (!stillCurrent()) return;
    if (info?.authoritative !== 'standalone' || typeof info.enabled !== 'boolean') {
      return { kind: 'unavailable' };
    }
    if (!info.enabled) return { kind: 'unpublished' };

    const facts = await rest('/ledger/projections', options);
    if (!Number.isSafeInteger(facts?.window_hours) || facts.window_hours < 0 ||
        typeof facts.sessions_bound !== 'boolean') {
      return { kind: 'unavailable' };
    }
    return { kind: 'ready', hours: facts.window_hours, bound: facts.sessions_bound };
  } catch (error) {
    return { kind: error?.status === 401 || error?.status === 403 ? 'denied' : 'unavailable' };
  }
}

function Status({ profile, rest }) {
  const [state, setState] = useState({ kind: 'loading' });
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let mounted = true;
    const stillCurrent = () => {
      const current = owner.get();
      return mounted && current?.connectionId === 'local' && current.profile === profile;
    };
    readPreview(rest, stillCurrent).then(next => {
      if (next && stillCurrent()) setState(next);
    });
    return () => { mounted = false; };
  }, [profile, rest, revision]);

  const status = state.kind === 'ready'
    ? jsxs('dl', { children: [
        jsx('dt', { children: 'Standalone Ledger' }), jsx('dd', { children: 'Available' }),
        jsx('dt', { children: 'Window (hours)' }), jsx('dd', { children: String(state.hours) }),
        jsx('dt', { children: 'Session registry bound' }), jsx('dd', { children: state.bound ? 'Yes' : 'No' })
      ] })
    : jsx('p', { children: messages[state.kind] });
  return jsxs('div', { className: 'space-y-3', children: [
    jsx('div', { role: 'status', children: status }),
    jsx(Button, {
      type: 'button',
      disabled: state.kind === 'loading',
      onClick: () => { setState({ kind: 'loading' }); setRevision(value => value + 1); },
      children: 'Refresh status'
    })
  ] });
}

function LedgerPreview({ rest }) {
  const scope = useValue(owner);
  // In WebApp, `local` is the gateway serving this page, not a saved connection
  // reached through its relay. The backend decides which profile may read Ledger.
  const profile = scope?.connectionId === 'local' ? scope.profile : null;
  return jsxs('section', { className: 'h-full overflow-auto space-y-3 p-4', 'aria-label': 'Ledger preview', children: [
    jsx('h1', { className: 'text-xl font-semibold', children: 'Ledger · native preview' }),
    jsx('p', { children: 'Read-only connection status. The standalone Ledger and its login remain separate.' }),
    profile
      ? jsx(Status, { profile, rest }, profile)
      : jsx('p', { role: 'status', children: 'Select a profile on this WebApp’s gateway to check Ledger status.' })
  ] });
}

export default {
  id: 'hermcp',
  name: 'H.E.R.M.CP',
  defaultEnabled: false,
  register(ctx) {
    ctx.registerMany([
      { id: 'ledger', area: ROUTES_AREA, title: 'Ledger', data: { path }, render: () => jsx(LedgerPreview, { rest: ctx.rest }) },
      { id: 'ledger-nav', area: SIDEBAR_NAV_AREA, data: { path, label: 'Ledger', codicon: 'book' } }
    ]);
  }
};
