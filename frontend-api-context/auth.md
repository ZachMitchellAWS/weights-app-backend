# Auth Service

Authentication endpoints for user management and JWT token operations.

---

## POST /auth/create-user
Creates a new user account.

**Auth:** API Key only

**Request:**
```json
{
  "emailAddress": "user@example.com",
  "password": "securePassword123",
  "appVersion": "1.1.6"
}
```

| Field | Type | Description |
|-------|------|-------------|
| `emailAddress` | string | Required |
| `password` | string | Required |
| `appVersion` | string \| null | **Optional.** Marketing version (`CFBundleShortVersionString`), max 32 chars. Stored once as `firstAppVersion` on the user-properties row. A malformed or missing value is ignored, never a 400 — registration must not fail over metadata. |

**Response (201):**
```json
{
  "userId": "uuid",
  "emailAddress": "user@example.com",
  "accessToken": "jwt...",
  "refreshToken": "jwt...",
  "accessTokenExpiresIn": 900,
  "refreshTokenExpiresIn": 604800
}
```

**Side Effects:**
- Creates user account and user properties record
- Sends welcome email asynchronously
- Records `firstAppVersion` when `appVersion` is supplied. This is the **only** write to that
  field anywhere in the API — `POST /user/properties` ignores it — so it is the sole opportunity
  to capture the version a user arrived on.

> The Apple sign-in endpoint (not yet documented here) accepts the same optional `appVersion`
> field, with identical handling. It is safe to send on every call: only a brand-new account
> creates a user-properties row, so a returning user cannot have theirs overwritten.

---

## POST /auth/login
Authenticates existing user.

**Auth:** API Key only

**Request:**
```json
{
  "emailAddress": "user@example.com",
  "password": "securePassword123"
}
```

| Field | Type | Description |
|-------|------|-------------|
| `emailAddress` | string | Required |
| `password` | string | Required |
| `clientType` | string | **Optional. iOS does not send it.** Only `"web"` is recognised: the refresh token then lasts `WEB_REFRESH_TOKEN_EXPIRATION_MINUTES` (14 days) instead of the default. Any other value, or no field, means the default. It can only shorten a token. Sent by the web server (`weights-app-web-frontend`), which keeps tokens server-side. |

**Response (200):**
```json
{
  "userId": "uuid",
  "emailAddress": "user@example.com",
  "accessToken": "jwt...",
  "refreshToken": "jwt...",
  "accessTokenExpiresIn": 900,
  "refreshTokenExpiresIn": 604800
}
```

`refreshTokenExpiresIn` reflects the lifetime actually issued, so it is `1209600` for `clientType: "web"`.

---

## POST /auth/refresh
Obtains new access token using refresh token.

**Auth:** API Key only

**Request:**
```json
{
  "refreshToken": "jwt..."
}
```

**Response (200):**
```json
{
  "userId": "uuid",
  "accessToken": "jwt...",
  "accessTokenExpiresIn": 900
}
```

---

## POST /auth/logout
Acknowledges a logout. **It does not invalidate anything server-side.**

**Auth:** API Key + Access Token

**Request:** No body required

**Response (200):**
```json
{
  "message": "Logged out successfully"
}
```

**Behavior:**
- Stateless: tokens are never stored by the backend, so nothing is revoked
- The refresh token remains valid until its own `exp`
- Client must clear stored tokens on logout

---

## POST /auth/initiate-password-reset
Sends 6-digit reset code via email.

**Auth:** API Key only

**Request:**
```json
{
  "emailAddress": "user@example.com"
}
```

**Response (200 - always):**
```json
{
  "message": "If an account exists for this email, a reset code has been sent"
}
```

**Security:**
- Always returns success (doesn't reveal if email exists)
- Code expires in 1 hour
- Rate limited: 3 attempts per hour per user

---

## POST /auth/confirm-password-reset
Validates reset code and updates password.

**Auth:** API Key only

**Request:**
```json
{
  "emailAddress": "user@example.com",
  "code": "123456",
  "newPassword": "newSecurePassword123"
}
```

**Response (200):**
```json
{
  "message": "Password reset successfully"
}
```
