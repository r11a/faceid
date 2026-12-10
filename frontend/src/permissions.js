export function hasPermission(session, tab) {
  if (session === undefined) return true;
  if (!session?.data || session.loading || session.error) return false;
  if (!session.data.enforced || session.data.role === 'admin') return true;
  return tab !== '*' && Array.isArray(session.data.tabs) && session.data.tabs.includes(tab);
}
