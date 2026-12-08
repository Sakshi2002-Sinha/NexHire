import { Check, Copy, KeyRound, Plus, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";

import { getErrorMessage } from "../api/axiosClient";
import { createToken, listTokens, mcpUrl, revokeToken } from "../api/tokensApi";
import Input from "../components/ui/Input";
import { ErrorNotice, Loading } from "../components/ui/States";

const EXPIRY_OPTIONS = [
  [30, "30 days"],
  [90, "90 days"],
  [365, "1 year"],
  ["never", "Never"],
];

const formatDate = (value) =>
  value ? new Date(value).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : null;

function CopyButton({ text, label = "Copy" }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    await navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };
  return (
    <button type="button" onClick={copy} className="btn-secondary shrink-0 px-3 py-2" aria-label={label}>
      {copied ? <Check size={14} /> : <Copy size={14} />}
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

function CodeBlock({ code, label }) {
  return (
    <div className="flex items-start gap-2">
      <pre className="min-w-0 flex-1 overflow-x-auto rounded-lg bg-ink/90 px-3.5 py-2.5 text-xs leading-relaxed text-paper">
        <code>{code}</code>
      </pre>
      <CopyButton text={code} label={label} />
    </div>
  );
}

function CreateTokenForm({ onCreated }) {
  const [name, setName] = useState("");
  const [expiry, setExpiry] = useState(90);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const created = await createToken({ name, expiresInDays: expiry === "never" ? null : expiry });
      setName("");
      onCreated(created);
    } catch (err) {
      setError(getErrorMessage(err, "Could not create the token."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="card space-y-4">
      <h2 className="text-lg">Create an access token</h2>
      <div className="grid gap-4 sm:grid-cols-[1fr_10rem]">
        <Input
          label="Name"
          placeholder="e.g. Claude on my laptop"
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={60}
          required
        />
        <div>
          <label htmlFor="token-expiry" className="mb-1.5 block text-sm font-medium">
            Expires
          </label>
          <select
            id="token-expiry"
            className="field"
            value={expiry}
            onChange={(e) => setExpiry(e.target.value === "never" ? "never" : Number(e.target.value))}
          >
            {EXPIRY_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
      </div>
      <ErrorNotice message={error} />
      <button type="submit" className="btn-primary" disabled={busy || !name.trim()}>
        <Plus size={16} />
        {busy ? "Creating..." : "Create token"}
      </button>
    </form>
  );
}

function NewTokenNotice({ token, endpoint }) {
  const command = `claude mcp add --transport http nexhire ${endpoint} --header "Authorization: Bearer ${token.token}"`;
  return (
    <section className="card space-y-4 border-accent bg-accent-soft/40" aria-live="polite">
      <div>
        <h2 className="text-lg">Your new token: {token.name}</h2>
        <p className="mt-1 text-sm text-muted">Copy it now. For your security it is not shown again.</p>
      </div>
      <CodeBlock code={token.token} label="Copy token" />
      <div>
        <p className="mb-1.5 text-sm font-medium">Connect Claude Code</p>
        <CodeBlock code={command} label="Copy command" />
      </div>
    </section>
  );
}

function TokenRow({ token, onRevoke }) {
  const [busy, setBusy] = useState(false);
  const revoke = async () => {
    if (!window.confirm(`Revoke "${token.name}"? Tools using it will lose access immediately.`)) return;
    setBusy(true);
    try {
      await onRevoke(token.id);
    } finally {
      setBusy(false);
    }
  };
  return (
    <li className="flex items-center gap-3 px-6 py-4">
      <KeyRound size={18} className="shrink-0 text-muted" />
      <div className="min-w-0 flex-1">
        <p className="truncate font-medium">{token.name}</p>
        <p className="text-xs text-muted">
          <code>{token.prefix}…</code> · created {formatDate(token.created_at)} ·{" "}
          {token.expires_at ? `expires ${formatDate(token.expires_at)}` : "never expires"} ·{" "}
          {token.last_used_at ? `last used ${formatDate(token.last_used_at)}` : "never used"}
        </p>
      </div>
      <button onClick={revoke} disabled={busy} className="btn-quiet px-2.5 hover:text-danger" title="Revoke">
        <Trash2 size={16} />
        <span className="hidden sm:inline">Revoke</span>
      </button>
    </li>
  );
}

function AiAccessPage() {
  const [tokens, setTokens] = useState(null);
  const [error, setError] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [created, setCreated] = useState(null);
  const endpoint = mcpUrl();

  useEffect(() => {
    let current = true;
    listTokens()
      .then((data) => {
        if (!current) return;
        setTokens(data);
        setError(null);
      })
      .catch((err) => current && setError(getErrorMessage(err, "Could not load your tokens.")));
    return () => {
      current = false;
    };
  }, [attempt]);

  const handleCreated = (token) => {
    setCreated(token);
    setTokens((list) => [token, ...(list || [])]);
  };

  const handleRevoke = async (tokenId) => {
    try {
      await revokeToken(tokenId);
      setTokens((list) => list.filter((t) => t.id !== tokenId));
      setCreated((c) => (c?.id === tokenId ? null : c));
    } catch (err) {
      setError(getErrorMessage(err, "Could not revoke the token."));
    }
  };

  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <h1 className="text-3xl">AI access</h1>
        <p className="mt-1 text-muted">
          Let Claude or another AI assistant read your interview history and scores through the Model Context
          Protocol (MCP). Access is read-only, and you can revoke a token at any time.
        </p>
      </div>

      <section className="card space-y-2">
        <p className="eyebrow">MCP server URL</p>
        <CodeBlock code={endpoint} label="Copy server URL" />
        <p className="text-xs text-muted">
          Use it with any MCP client that supports Streamable HTTP, sending{" "}
          <code>Authorization: Bearer &lt;token&gt;</code>.
        </p>
      </section>

      {created && <NewTokenNotice token={created} endpoint={endpoint} />}
      <CreateTokenForm onCreated={handleCreated} />

      <section className="space-y-3">
        <h2 className="text-lg">Active tokens</h2>
        {error ? (
          <ErrorNotice message={error} onRetry={() => setAttempt((n) => n + 1)} />
        ) : !tokens ? (
          <Loading label="Loading tokens..." />
        ) : tokens.length === 0 ? (
          <p className="card text-sm text-muted">No active tokens. Create one above to connect an AI tool.</p>
        ) : (
          <ul className="card divide-y divide-line p-0">
            {tokens.map((token) => (
              <TokenRow key={token.id} token={token} onRevoke={handleRevoke} />
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

export default AiAccessPage;
