import React from 'react';
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import AuthModal from './AuthModal';

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.unstubAllGlobals();
});

function signIn(role, onSuccess) {
  render(<AuthModal isOpen initialRole={role} onSuccess={onSuccess} />);
  fireEvent.change(screen.getByPlaceholderText('your.email@domain.com'), { target: { value: 'demo@example.test' } });
  fireEvent.change(screen.getByPlaceholderText('••••••••'), { target: { value: 'sample-password' } });
  const submit = screen.getByRole('button', { name: /Sign In as/ });
  fireEvent.click(submit);
  return submit;
}

it.each(['recruiter', 'candidate'])('recovers from an empty proxy error for %s', async role => {
  const onSuccess = vi.fn();
  const user = { id: 'user-id', role };
  const request = vi.fn()
    .mockResolvedValueOnce(new Response('', { status: 500 }))
    .mockResolvedValueOnce(Response.json({ user, access_token: 'test-session' }));
  vi.stubGlobal('fetch', request);
  const submit = signIn(role, onSuccess);
  expect(await screen.findByText(/Cannot reach the Candidly server/)).toBeVisible();
  expect(onSuccess).not.toHaveBeenCalled();
  expect(localStorage.getItem('candidly-auth-token')).toBeNull();
  fireEvent.click(submit);
  await waitFor(() => expect(onSuccess).toHaveBeenCalledWith({ ...user, access_token: 'test-session' }));
  expect(JSON.parse(request.mock.calls[1][1].body).role).toBe(role);
  expect(localStorage.getItem('candidly-auth-token-' + role)).toBe('test-session');
});

it.each([
  [401, '{"detail":"Invalid email or password."}', /Invalid email or password/],
  [403, '{"detail":"Select the candidate portal."}', /Select the candidate portal/],
  [200, '<html>Login</html>', /invalid response/],
  [200, '{}', /valid session/],
])('rejects an invalid sign-in response with status %s', async (status, body, expected) => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { status })));
  const onSuccess = vi.fn();
  signIn('candidate', onSuccess);
  expect(await screen.findByText(expected)).toBeVisible();
  expect(onSuccess).not.toHaveBeenCalled();
});
