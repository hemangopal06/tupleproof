/** True in the build that runs without a server. Set in vite.config.ts. */
declare const __STATIC__: boolean;

interface ImportMetaEnv {
  /** Address of the source repository, shown in the header when set. */
  readonly VITE_REPO_URL?: string;
}
