<script setup lang="ts">
import { ref } from 'vue'
import { downloadExport, saveBlob, type ExportParams } from '@/api/exports'
import Icon from '@/components/common/Icon.vue'

/** One click: download an Excel workbook of the page's current selection. */
const props = withDefaults(defineProps<{ path: string; params?: ExportParams; disabled?: boolean; variant?: 'solid' | 'light' }>(),
  { params: () => ({}), disabled: false, variant: 'solid' })
const busy = ref(false)
const error = ref('')

async function download() {
  if (busy.value || props.disabled) return
  busy.value = true
  error.value = ''
  try {
    const { blob, filename } = await downloadExport(props.path, props.params)
    saveBlob(blob, filename)
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="flex flex-col items-end gap-1">
    <button
      type="button" data-export-excel
      class="focus-ring inline-flex items-center gap-1.5 whitespace-nowrap rounded-md px-3.5 py-2 text-sm font-semibold transition disabled:cursor-not-allowed disabled:opacity-50"
      :class="variant === 'light' ? 'bg-white text-navy shadow-sm hover:bg-blue-50' : 'bg-navy text-white hover:opacity-90'"
      :disabled="busy || disabled" :aria-busy="busy" @click="download"
    >
      <Icon name="download" :size="15" />{{ busy ? 'Preparing…' : 'Export Excel' }}
    </button>
    <p v-if="error" role="alert" class="max-w-72 text-right text-xs" :class="variant === 'light' ? 'text-red-100' : 'text-red-700'">{{ error }}</p>
  </div>
</template>
