<!-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------->

<script lang="ts">
  import { CheckCircle, WarningCircle, X } from "phosphor-svelte";

  import type { ImportNotice } from "$lib/stores/importNoticesStore.svelte";

  interface Props {
    /** The notices to show, oldest first. */
    notices: ImportNotice[];
    onDismiss: (id: number) => void;
  }

  let { notices, onDismiss }: Props = $props();
</script>

<!-- On the left, the newest lowest, high enough (bottom-18) to clear the explorer's pagination bar:
     its range summary, "1–4 of 4 records", is a count an import changes, as is the count of records
     in the top right; the bottom right holds the import tray. Always there, empty or not: a screen
     reader announces what is added to a live region it already knows. Only the notices take clicks:
     the column around them lets them through to the page. -->
<div
  class="pointer-events-none fixed bottom-18 left-4 z-40 flex w-96 max-w-[calc(100vw-2rem)] flex-col gap-2"
  aria-live="polite"
>
  {#each notices as notice (notice.id)}
    <div
      class="pointer-events-auto flex items-start gap-2 rounded-xl border border-border bg-card p-3 shadow-glass-lg animate-in fade-in slide-in-from-left-2 duration-300"
      role={notice.tone === "error" ? "alert" : "status"}
    >
      {#if notice.tone === "error"}
        <WarningCircle weight="fill" class="mt-0.5 h-4 w-4 shrink-0 text-destructive" />
      {:else}
        <CheckCircle weight="fill" class="mt-0.5 h-4 w-4 shrink-0 text-primary" />
      {/if}
      <p class="min-w-0 flex-1 text-sm text-foreground line-clamp-3">{notice.text}</p>
      <button
        type="button"
        class="shrink-0 rounded p-0.5 text-muted-foreground hover:text-foreground"
        aria-label="Dismiss"
        onclick={() => onDismiss(notice.id)}
      >
        <X weight="bold" class="h-3.5 w-3.5" />
      </button>
    </div>
  {/each}
</div>
