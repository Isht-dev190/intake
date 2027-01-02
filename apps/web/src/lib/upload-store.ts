/**
 * The inbox's upload rows, kept outside the upload panel (follow-up 316): a module-level store,
 * so the rows, their files and their `Idempotency-Key`s outlive the panel. Moving to another
 * page inside the app (`g r`, `g u`, the palette, the header's links, Open on a row) unmounts
 * the panel but not this module, so on return the rows are shown again, uploads that were in
 * flight have finished into their rows, and a failed row can still be retried with its key.
 *
 * What it can't keep: a reload, a closed tab or a typed URL ends the page's JavaScript, and the
 * rows, the files and the keys with it (the panel still warns before unload while a row is
 * unsent). Nothing is written to sessionStorage: a key without its file can't be retried
 * safely, and a file's bytes are not stored.
 *
 * Whose rows they are: the inbox tells the store who is signed in (`claim`, with the account's
 * tenant and actor from /whoami). Another account's rows are dropped before they are shown
 * (`rowsFor` hides them until `claim` has dropped them), the same account's are kept, so the
 * "Sign in" button on a refused upload (follow-up 320) brings the person back to their rows.
 * An explicit sign-out also empties the store (`app/sign-in/forget-uploads.tsx`); the Sign out
 * buttons say first what it would drop (`components/sign-out-button.tsx`, follow-up 334).
 *
 * `createUploadStore` takes its I/O as arguments, so `scripts/upload-store.test.mjs` drives it
 * without a browser; `uploadStore` is the browser's one instance.
 */

import {
  UPLOAD_CONCURRENCY,
  UPLOAD_MAX_BYTES,
  checkFile,
  isFinished,
  itemAnswered,
  itemChecked,
  itemProgress,
  itemRetried,
  itemSignedIn,
  itemStarted,
  newItem,
  newUploadKey,
  readHead,
  sendUpload,
  type UploadAnswer,
  type UploadItem,
} from "@/lib/upload";

export type UploadIO = {
  send: (file: File, key: string, onProgress: (fraction: number) => void) => Promise<UploadAnswer>;
  head: (file: Blob) => Promise<Uint8Array>;
  newKey: () => string;
  concurrency: number;
};

/** What a row's answer was, for the panel's announcement and its inbox refresh. */
export type UploadAnswered = { name: string; answer: UploadAnswer };

export type UploadStore = {
  /** The rows, in the order added; the same array until something changes. */
  getSnapshot: () => readonly UploadItem[];
  /** The server render has no rows (uploads start only from a browser event). */
  getServerSnapshot: () => readonly UploadItem[];
  subscribe: (listener: () => void) => () => void;
  /** Called once per answer; an unmounted panel has no listener, and the row still updates. */
  onAnswer: (listener: (event: UploadAnswered) => void) => () => void;
  /**
   * Add files: one row and one key each, checked (against `maxBytes`, the API's cap from
   * /whoami, else its default) and then queued. Returns how many.
   */
  add: (files: Iterable<File>, maxBytes?: number) => number;
  /** Queue a failed row again with the same key; anything else is left as it is. */
  retry: (id: string) => void;
  clearFinished: () => void;
  /**
   * Drop every row, file and key. An upload in flight still finishes on the server and keeps
   * its concurrency slot until it does; its answer changes no row.
   */
  forget: () => void;
  /**
   * `owner` (an account key) is signed in: if the rows belong to another account they are
   * dropped (`forget`); the same account, or rows no account has claimed yet, are kept, and a
   * row refused for want of a session becomes retryable (`itemSignedIn`).
   */
  claim: (owner: string) => void;
  /**
   * The rows to show to `owner` (null: not known): all of them for the account that claimed
   * them, or before any claim; none for anyone else, or when it isn't known who is signed in.
   */
  rowsFor: (owner: string | null) => readonly UploadItem[];
  /** How many uploads are in flight now, this epoch's and earlier ones'. */
  inFlight: () => number;
};

const NO_ROWS: readonly UploadItem[] = [];

const SEND_THREW: UploadAnswer = {
  ok: false,
  message: "The upload failed in this page. Retrying sends the same key.",
  retryable: true,
  retryAfterS: null,
  signIn: false,
};

export function createUploadStore(io: UploadIO): UploadStore {
  let items: readonly UploadItem[] = NO_ROWS;
  const files = new Map<string, { file: File; key: string }>();
  const ready: string[] = [];
  const listeners = new Set<() => void>();
  const answerListeners = new Set<(event: UploadAnswered) => void>();
  let running = 0;
  let nextId = 0;
  // `forget` starts a new epoch: answers from an older one change no row.
  let epoch = 0;
  // The account the rows belong to; undefined until the inbox first says who is signed in.
  let owner: string | undefined;

  const emit = () => {
    for (const listener of listeners) listener();
  };
  const update = (id: string, change: (item: UploadItem) => UploadItem) => {
    let changed = false;
    const next = items.map((item) => {
      if (item.id !== id) return item;
      const after = change(item);
      if (after !== item) changed = true;
      return after;
    });
    if (changed) {
      items = next;
      emit();
    }
  };

  // `running` is not reset here (follow-up 334): an upload in flight keeps its slot until its
  // answer comes, so right after `forget` no more than `concurrency` requests run at once.
  const forget = () => {
    epoch += 1;
    files.clear();
    ready.length = 0;
    owner = undefined;
    if (items.length === 0) return;
    items = NO_ROWS;
    emit();
  };

  const pump = () => {
    while (running < io.concurrency && ready.length > 0) {
      const id = ready.shift() as string;
      const source = files.get(id);
      if (source === undefined) continue; // cleared meanwhile
      const started = epoch;
      running += 1;
      update(id, itemStarted);
      void io
        .send(source.file, source.key, (fraction) => {
          if (started === epoch) update(id, (it) => itemProgress(it, fraction));
        })
        .then(
          (answer) => answer,
          // `send` should never reject (`sendUpload` doesn't); if one does, the slot is still
          // given back and the row can be retried with its key.
          (): UploadAnswer => SEND_THREW,
        )
        .then((answer) => {
          running -= 1; // given back whichever epoch the upload started in
          try {
            if (started === epoch) {
              update(id, (it) => itemAnswered(it, answer));
              for (const listener of answerListeners) {
                try {
                  listener({ name: source.file.name, answer });
                } catch (cause) {
                  console.error("upload answer listener failed", cause); // the row is updated
                }
              }
            }
          } finally {
            // A listener that throws (an unmounted panel's setState, a bug) can't stall the queue.
            pump();
          }
        });
    }
  };

  return {
    getSnapshot: () => items,
    getServerSnapshot: () => NO_ROWS,
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    onAnswer(listener) {
      answerListeners.add(listener);
      return () => answerListeners.delete(listener);
    },
    add(list, maxBytes = UPLOAD_MAX_BYTES) {
      const added: UploadItem[] = [];
      for (const file of list) {
        // One key per file, made now and kept through every retry of this row.
        const item = newItem(`upload-${nextId++}`, file.name, file.size, io.newKey());
        files.set(item.id, { file, key: item.key });
        added.push(item);
      }
      if (added.length === 0) return 0;
      items = [...items, ...added];
      emit();
      const started = epoch;
      for (const item of added) {
        const { file } = files.get(item.id) as { file: File };
        void io
          .head(file)
          .then(
            (head) => checkFile(file.size, head, maxBytes),
            () => "The file couldn’t be read.",
          )
          .then((problem) => {
            if (started !== epoch) return;
            update(item.id, (it) => itemChecked(it, problem));
            if (problem === null) {
              ready.push(item.id);
              pump();
            }
          });
      }
      return added.length;
    },
    retry(id) {
      const item = items.find((i) => i.id === id);
      if (item === undefined || item.state !== "failed") return;
      update(id, itemRetried);
      ready.push(id);
      pump();
    },
    clearFinished() {
      const kept = items.filter((i) => !isFinished(i));
      if (kept.length === items.length) return;
      for (const item of items) if (isFinished(item)) files.delete(item.id);
      items = kept;
      emit();
    },
    forget,
    claim(account) {
      if (owner !== undefined && owner !== account) forget();
      owner = account;
      const next = items.map(itemSignedIn);
      if (next.some((item, n) => item !== items[n])) {
        items = next;
        emit();
      }
    },
    inFlight: () => running,
    rowsFor(account) {
      if (owner === undefined) return account === null && items.length > 0 ? NO_ROWS : items;
      return account === owner ? items : NO_ROWS;
    },
  };
}

/** The browser's store: one per page load, shared by every mount of the upload panel. */
export const uploadStore = createUploadStore({
  send: sendUpload,
  head: readHead,
  newKey: newUploadKey,
  concurrency: UPLOAD_CONCURRENCY,
});
