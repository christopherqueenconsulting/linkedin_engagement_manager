/**
 * Where a connection attempt ends when it cannot go on (issue #2692): the server's authorize step
 * sends a request it will not redirect back to the app (an unknown app, a return address it did not
 * register) here, and so does the consent page when a request expired, was already answered or was
 * started in another browser. `reason` is a fixed code, never anything the app chose; an unknown
 * one reads as the generic message.
 */
export type OAuthErrorReason =
  | 'expired'
  | 'already_decided'
  | 'browser_mismatch'
  | 'not_found'
  | 'session_scope'
  | 'unknown_client'
  | 'redirect_mismatch'
  | 'invalid_request'
  | 'rate_limited'
  | 'temporarily_unavailable'
  | 'unsafe_redirect'

const COPY: Record<OAuthErrorReason, { title: string; body: string }> = {
  expired: {
    title: 'This request expired',
    body: 'A connection request lasts 10 minutes. Go back to the app and connect again.',
  },
  already_decided: {
    title: 'This request was already answered',
    body: 'It was approved or denied already. If the app is not connected, start again from the app.',
  },
  browser_mismatch: {
    title: 'Start again from the app in this browser',
    body: 'This request was started in a different browser, or this browser lost its cookie for it. ' +
      'Go back to the app and connect again from this browser.',
  },
  not_found: {
    title: 'We could not find this request',
    body: 'The link is incomplete or no longer valid. Go back to the app and connect again.',
  },
  session_scope: {
    title: 'Finish signing in first',
    body: 'This sign-in cannot connect apps yet. Finish setting up your sign-in in LEM, then start ' +
      'again from the app.',
  },
  unknown_client: {
    title: 'LEM does not know this app',
    body: 'The app is not registered with LEM any more. Remove the LEM connector in the app, add it ' +
      'again, and connect.',
  },
  redirect_mismatch: {
    title: 'The return address does not match',
    body: 'The app asked LEM to send you to an address it did not register, so LEM stopped. Remove the ' +
      'LEM connector in the app and add it again.',
  },
  invalid_request: {
    title: 'The app sent a request LEM cannot use',
    body: 'Connect again from the app. If this keeps happening, the app may not support LEM yet.',
  },
  rate_limited: {
    title: 'Too many attempts',
    body: 'Wait a minute, then connect again from the app.',
  },
  temporarily_unavailable: {
    title: 'Connecting apps is unavailable right now',
    body: 'Nothing was connected. Try again later from the app.',
  },
  unsafe_redirect: {
    title: 'LEM stopped before sending you on',
    body: 'The return address did not match the one the app registered. If you approved, you can ' +
      'disconnect the app on the Agents page under Connected apps.',
  },
}

const GENERIC = {
  title: 'Something went wrong connecting the app',
  body: 'Nothing changed in your LEM account. Go back to the app and connect again.',
}

export function errorCopy(reason: string | null): { title: string; body: string } {
  return reason && Object.prototype.hasOwnProperty.call(COPY, reason) ? COPY[reason as OAuthErrorReason] : GENERIC
}
