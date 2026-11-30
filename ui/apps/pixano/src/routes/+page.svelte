<!-------------------------------------
Copyright: CEA-LIST/DIASI/SIALV/LVA
Author : pixano@cea.fr
License: CECILL-C
-------------------------------------->

<script lang="ts">
  import DatasetsLibrary from "../components/library/DatasetsLibrary.svelte";
  import { changesLibrary } from "$lib/utils/importRefresh";
  import { refreshOnImport } from "$lib/utils/refreshOnImport.svelte";

  // A dataset an import created, or added records to, shows without a reload: the root layout
  // reads the list of datasets again.
  refreshOnImport(changesLibrary);
</script>

<div class="h-full min-w-0 px-6 py-2 bg-background flex flex-col overflow-hidden">
  <DatasetsLibrary />
</div>
