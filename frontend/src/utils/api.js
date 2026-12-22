const unavailable = 'Cannot reach the Candidly server. Please try again in a moment.';

// A stopped API can produce an empty 500 or an HTML error from the proxy.
// Keep client-facing validation errors, without rendering raw server output.
export async function requestJson(url, options, fallback) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (error) {
    if (error.name === 'AbortError') throw error;
    throw new Error(unavailable);
  }
  if (response.status >= 500) throw new Error(unavailable);

  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error(response.ok ? 'The server returned an invalid response. Please try again.' : fallback);
  }
  if (!response.ok) {
    const detail = data?.detail;
    const message = typeof detail === 'string' ? detail : detail?.[0]?.msg;
    throw new Error(message || fallback);
  }
  return data;
}
