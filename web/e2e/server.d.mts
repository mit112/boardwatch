export interface Viewer {
  /** `http://127.0.0.1:<port>`, no trailing slash. */
  origin: string;
  token: string;
  /** The URL the command prints: the origin with the token in the fragment. */
  url: string;
}

/** Seeds a synthetic store in a scratch folder and serves it. `stop` ends the server and deletes it. */
export function startViewer(): Promise<Viewer & { stop: () => Promise<void> }>;
