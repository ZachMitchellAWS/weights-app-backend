const API_URL = import.meta.env.VITE_API_URL;

// The signed token from the email link (`?t=`) is the only credential. It is passed straight
// through; the backend verifies it. See services/email/lambda/utils/unsubscribe_tokens.py.

export interface EmailCategory {
  key: string;
  name: string;
  description: string;
  subscribed: boolean;
}

export interface EmailPreferences {
  categories: EmailCategory[];
  optedOutAll: boolean;
  // The category of the email the link came from, if it is one of the above.
  highlighted: string | null;
}

async function call(method: "GET" | "POST", token: string, body?: unknown): Promise<EmailPreferences> {
  const response = await fetch(
    `${API_URL}/email/preferences?t=${encodeURIComponent(token)}`,
    {
      method,
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    }
  );
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(data.error || `Request failed (${response.status})`);
  }
  return data as EmailPreferences;
}

export function getEmailPreferences(token: string): Promise<EmailPreferences> {
  return call("GET", token);
}

export function saveEmailPreferences(
  token: string,
  optedOut: string[],
  all: boolean
): Promise<EmailPreferences> {
  return call("POST", token, { optedOut, all });
}
