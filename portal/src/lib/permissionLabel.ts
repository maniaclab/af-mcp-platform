/**
 * permissionLabel.ts — the human-readable form of a permission identifier.
 *
 * Identifiers (`read_metadata`) are what policy.yaml and the API use; people
 * read the label (`Read metadata`). Display only: never send a label back to
 * the API, and show the identifier wherever an administrator needs to match it.
 *
 * A namespaced identifier (`platform:diagnostics:read`) reads as
 * `Platform: diagnostics (read)`: the namespace, then the resource, with a
 * trailing action segment in parentheses.
 */
function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function permissionLabel(name: string): string {
  const [namespace, ...rest] = name.split(':').map((part) => part.replaceAll('_', ' '));
  if (rest.length === 0) return capitalize(namespace);
  const action = rest.length > 1 ? ` (${rest.pop()})` : '';
  return `${capitalize(namespace)}: ${rest.join(' ')}${action}`;
}
