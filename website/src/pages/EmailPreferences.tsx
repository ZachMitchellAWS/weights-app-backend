import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  EmailPreferences as Prefs,
  getEmailPreferences,
  saveEmailPreferences,
} from "../api/emailPreferences";

// Reached from the footer of every content email: /email/preferences?t=<signed token>.
//
// LOADING THE PAGE CHANGES NOTHING. Mail providers and corporate link scanners fetch every URL
// in an email; if visiting unsubscribed you, people would be unsubscribed by robots. Only a
// button press writes. (The one-click Unsubscribe that Gmail and Yahoo show is a separate POST
// straight to the API — it never comes through this page.)
//
// Account email — password resets — is not listed and cannot be turned off here.

type Status = "loading" | "ready" | "saving" | "saved" | "invalid" | "error";

function EmailPreferences() {
  const [searchParams] = useSearchParams();
  const token = searchParams.get("t") || "";

  const [prefs, setPrefs] = useState<Prefs | null>(null);
  const [subscribed, setSubscribed] = useState<Record<string, boolean>>({});
  const [status, setStatus] = useState<Status>("loading");
  const [errorMessage, setErrorMessage] = useState("");

  const apply = (p: Prefs) => {
    setPrefs(p);
    setSubscribed(
      Object.fromEntries(p.categories.map((c) => [c.key, !p.optedOutAll && c.subscribed]))
    );
  };

  useEffect(() => {
    if (!token) {
      setStatus("invalid");
      return;
    }
    getEmailPreferences(token)
      .then((p) => {
        apply(p);
        setStatus("ready");
      })
      .catch((err) => {
        setStatus("invalid");
        setErrorMessage(err instanceof Error ? err.message : "");
      });
  }, [token]);

  const save = async (all: boolean) => {
    if (!prefs) return;
    setStatus("saving");
    setErrorMessage("");
    try {
      const optedOut = all
        ? prefs.categories.map((c) => c.key)
        : prefs.categories.filter((c) => !subscribed[c.key]).map((c) => c.key);
      apply(await saveEmailPreferences(token, optedOut, all));
      setStatus("saved");
    } catch (err) {
      setStatus("error");
      setErrorMessage(
        err instanceof Error ? err.message : "Something went wrong. Please try again."
      );
    }
  };

  if (status === "loading") {
    return <div className="email-prefs-page"><p className="email-prefs-muted">Loading…</p></div>;
  }

  if (status === "invalid" || !prefs) {
    return (
      <div className="email-prefs-page">
        <h1>Email preferences</h1>
        <div className="error-message">
          {errorMessage || "This link is invalid or incomplete."} Please use the link at the
          bottom of one of our emails.
        </div>
        {styles}
      </div>
    );
  }

  const allOff = prefs.categories.every((c) => !subscribed[c.key]);

  return (
    <div className="email-prefs-page">
      <h1>Email preferences</h1>
      <p className="email-prefs-muted">
        Choose which emails you get from Lift the Bull. Emails about your account, such as
        password resets, always send.
      </p>

      {prefs.optedOutAll && status !== "saving" && (
        <div className="email-prefs-banner">
          You’re unsubscribed from all of these. Tick any you’d like back and save.
        </div>
      )}

      <div className="email-prefs-list">
        {prefs.categories.map((c) => (
          <label
            key={c.key}
            className={
              "email-prefs-row" + (prefs.highlighted === c.key ? " email-prefs-row--from" : "")
            }
          >
            <input
              type="checkbox"
              checked={!!subscribed[c.key]}
              onChange={(e) => {
                setSubscribed({ ...subscribed, [c.key]: e.target.checked });
                if (status === "saved") setStatus("ready");
              }}
            />
            <span>
              <span className="email-prefs-name">{c.name}</span>
              <span className="email-prefs-desc">{c.description}</span>
              {prefs.highlighted === c.key && (
                <span className="email-prefs-from">The email you came from</span>
              )}
            </span>
          </label>
        ))}
      </div>

      {status === "error" && <div className="error-message">{errorMessage}</div>}
      {status === "saved" && <div className="success-message">Saved.</div>}

      <div className="email-prefs-actions">
        <button
          className="email-prefs-save"
          disabled={status === "saving"}
          onClick={() => save(false)}
        >
          {status === "saving" ? "Saving…" : "Save preferences"}
        </button>
        <button
          className="email-prefs-all"
          disabled={status === "saving" || (prefs.optedOutAll && allOff)}
          onClick={() => save(true)}
        >
          Unsubscribe from all
        </button>
      </div>
      {styles}
    </div>
  );
}

const styles = (
  <style>{`
    .email-prefs-page {
      max-width: 560px;
      margin: 0 auto;
      padding: 2rem 0;
    }
    .email-prefs-muted {
      color: var(--color-text-secondary);
    }
    .email-prefs-banner {
      background-color: var(--color-surface);
      border: 1px solid var(--color-border);
      border-radius: 10px;
      padding: 0.75rem 1rem;
      margin-bottom: 1rem;
      color: var(--color-text-secondary);
    }
    .email-prefs-list {
      display: flex;
      flex-direction: column;
      gap: 0.75rem;
      margin: 1.5rem 0;
    }
    .email-prefs-row {
      display: flex;
      gap: 0.85rem;
      align-items: flex-start;
      background-color: var(--color-surface);
      border: 1px solid var(--color-border);
      border-radius: var(--radius-card);
      padding: 1rem 1.1rem;
      cursor: pointer;
    }
    .email-prefs-row--from {
      border-color: var(--color-accent);
    }
    .email-prefs-row input {
      margin-top: 0.25rem;
      width: 1.1rem;
      height: 1.1rem;
      accent-color: var(--color-accent);
      flex-shrink: 0;
    }
    .email-prefs-name {
      display: block;
      font-weight: 600;
    }
    .email-prefs-desc {
      display: block;
      font-size: 0.9rem;
      color: var(--color-text-secondary);
      margin-top: 0.15rem;
    }
    .email-prefs-from {
      display: inline-block;
      font-size: 0.75rem;
      color: var(--color-accent);
      margin-top: 0.4rem;
    }
    .email-prefs-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-top: 1.25rem;
    }
    .email-prefs-actions button {
      font: inherit;
      font-weight: 600;
      border-radius: var(--radius-button);
      padding: 0.75rem 1.25rem;
      cursor: pointer;
    }
    .email-prefs-actions button:disabled {
      opacity: 0.5;
      cursor: default;
    }
    .email-prefs-save {
      background-color: var(--color-accent);
      color: var(--color-accent-ink);
      border: none;
    }
    .email-prefs-all {
      background: none;
      color: var(--color-text);
      border: 1px solid var(--color-border);
    }
    .email-prefs-page .success-message {
      background-color: var(--color-surface);
      border: 1px solid var(--color-success);
      border-radius: 8px;
      padding: 0.75rem 1rem;
      color: var(--color-success);
    }
    .email-prefs-page .error-message {
      color: var(--color-error);
      font-size: 0.9rem;
      margin: 0.75rem 0;
    }
  `}</style>
);

export default EmailPreferences;
