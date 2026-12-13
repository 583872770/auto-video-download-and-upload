<script setup lang="ts">
import { computed, provide, ref, shallowRef, watch } from 'vue';
import {
  contextMenuItems,
  VueFinder,
  type ConfigDefaults,
  type DirEntry,
  type Driver,
  type FeaturesConfig,
} from 'vuefinder';
import zhCN from 'vuefinder/dist/locales/zhCN.js';
import 'vuefinder/dist/style.css';
import { api } from '../../../api';
import { bootstrap } from '../../../bootstrap';
import ListPagination from '../../../components/ListPagination.vue';
import WorkspaceDialog from '../../../components/WorkspaceDialog.vue';
import { useCursorPagination } from '../../../composables/cursorPagination';
import { useInstances } from '../../../stores/instances';
import { finderPath, relativePath, toFinderEntry, type SavedPage } from './savedFiles';

const props = defineProps<{ endpoint: string }>();
const instances = useInstances();
const boot = bootstrap();
const admin = !boot.role || boot.role === 'admin';
const ready = computed(() => !boot.fleetEnabled || !!instances.selectedId);
provide('VueFinderOptions', { locale: 'zhCN', i18n: { zhCN } });

const features: FeaturesConfig = {
  edit: false,
  newfile: false,
  newfolder: false,
  preview: false,
  archive: false,
  unarchive: false,
  search: false,
  rename: false,
  upload: false,
  delete: false,
  download: false,
  language: false,
  move: false,
  copy: false,
  history: false,
  theme: false,
  pinned: false,
  fullscreen: false,
};
const directory = ref('');
const queryDirectory = ref('');
const cursor = ref<string | null>(null);
const history = ref<Array<string | null>>([]);
const pagination = useCursorPagination(cursor, history);
const searchInput = ref('');
const search = ref('');
const currentQuery = computed(() => directory.value === queryDirectory.value);
type DirectoryResult = { page?: SavedPage; error?: string };
const snapshot = shallowRef(new Map<string, DirectoryResult>());
const result = computed(() => snapshot.value.get(directory.value));
const page = computed(() => result.value?.page);
const currentPath = computed(() => {
  if (!page.value) return '';
  const separator = page.value.root.includes('\\') ? '\\' : '/';
  return directory.value
    ? page.value.root + separator + directory.value.replaceAll('/', separator)
    : page.value.root;
});
const finderVersion = ref(0);
const config = shallowRef<ConfigDefaults>({});
const driver = shallowRef<Driver>();
const selected = shallowRef<DirEntry[]>([]);
const targets = shallowRef<DirEntry[]>([]);
const deleting = ref(false);
const message = ref('');
const deleteError = ref('');

function canDelete(items: DirEntry[]) {
  return (
    admin &&
    !!page.value &&
    !page.value.shared &&
    items.length > 0 &&
    items.every(
      (item) => item.type === 'file' && !item.read_only && item.dir === finderPath(directory.value),
    )
  );
}

function confirmDelete(items: DirEntry[]) {
  if (!canDelete(items)) return;
  targets.value = items;
  deleteError.value = '';
}

const menu = [
  ...contextMenuItems,
  {
    id: 'delete-task-files',
    title: () => '删除文件',
    show: (_finder, { items, target }) => {
      if (!target) return false;
      return canDelete(items.some((item) => item.path === target.path) ? items : [target]);
    },
    action: (_finder, items) => confirmDelete(items),
    order: 160,
  },
] satisfies typeof contextMenuItems;

function reopen() {
  const version = ++finderVersion.value;
  const scope = instances.scope();
  const endpoint = props.endpoint;
  const queryPath = queryDirectory.value;
  const queryCursor = cursor.value || '';
  const querySearch = search.value;
  snapshot.value = new Map();
  selected.value = [];
  config.value = {
    initialPath: finderPath(directory.value),
    view: 'list',
    persist: false,
    showTreeView: false,
    showMenuBar: false,
    showHiddenFiles: true,
    showThumbnails: false,
  };
  const unsupported = (): never => {
    throw new Error('任务文件管理不支持此操作。');
  };
  driver.value = {
    async list({ path, signal } = {}) {
      const relative = relativePath(path || finderPath(''));
      const dirname = finderPath(relative);
      const response = { storages: ['task'], dirname, files: [] as DirEntry[], read_only: true };
      const query = new URLSearchParams({
        directory: relative,
        after: relative === queryPath ? queryCursor : '',
        search: relative === queryPath ? querySearch : '',
      });
      let loaded: DirectoryResult;
      try {
        const data = await api.request<SavedPage>(endpoint + '?' + query, { scope, signal });
        loaded = { page: data };
        response.files = data.items.map((item) =>
          toFinderEntry(relative, item, admin && !data.shared),
        );
        response.read_only = !admin || data.shared;
      } catch (failure) {
        loaded = { error: failure instanceof Error ? failure.message : '读取目录失败。' };
      }
      if (version === finderVersion.value && scope.isCurrent() && !signal?.aborted) {
        snapshot.value = new Map(snapshot.value).set(relative, loaded);
      }
      return response;
    },
    delete: unsupported,
    rename: unsupported,
    copy: unsupported,
    move: unsupported,
    archive: unsupported,
    unarchive: unsupported,
    createFile: unsupported,
    createFolder: unsupported,
    getContent: unsupported,
    getPreviewUrl: unsupported,
    getDownloadUrl: unsupported,
    search: unsupported,
    save: unsupported,
  };
}

function followDirectory(path: string) {
  const next = relativePath(path || finderPath(''));
  if (next === directory.value) return;
  directory.value = next;
  searchInput.value = currentQuery.value ? search.value : '';
  message.value = '';
}

function applySearch() {
  queryDirectory.value = directory.value;
  search.value = searchInput.value.trim();
  pagination.reset();
  reopen();
}

function turnPage(next: boolean) {
  if (!currentQuery.value) {
    pagination.reset();
    queryDirectory.value = directory.value;
    search.value = '';
  }
  if (pagination.move(next, page.value?.next_cursor)) reopen();
}

async function deleteFiles() {
  const items = targets.value;
  if (deleting.value || !canDelete(items)) return;
  const scope = instances.scope();
  const endpoint = props.endpoint;
  const current = () => scope.isCurrent() && endpoint === props.endpoint;
  deleting.value = true;
  deleteError.value = '';
  let removed = 0;
  try {
    // 逐个调用已有接口。保留未处理项，重试时避开已确认删除的文件。
    for (const item of items) {
      await api.request(endpoint, {
        method: 'DELETE',
        scope,
        body: { path: relativePath(item.path) },
      });
      removed++;
    }
    if (!current()) return;
    targets.value = [];
    message.value = '已删除 ' + removed + ' 个文件。';
    if (currentQuery.value && page.value?.items.length === removed && !page.value.next_cursor) {
      pagination.move(false);
    }
  } catch (failure) {
    if (!current()) return;
    targets.value = items.slice(removed);
    const reason = failure instanceof Error ? failure.message : '删除文件失败。';
    deleteError.value = removed ? '已删除 ' + removed + ' 个文件。' + reason : reason;
  } finally {
    deleting.value = false;
    if (current()) reopen();
  }
}

watch(
  [() => props.endpoint, () => instances.epoch, ready],
  () => {
    directory.value = queryDirectory.value = searchInput.value = search.value = '';
    message.value = deleteError.value = '';
    targets.value = [];
    pagination.reset();
    reopen();
  },
  { immediate: true },
);
</script>

<template>
  <section class="card">
    <div class="section-heading">
      <h2>文件管理</h2>
      <span class="muted">{{ instances.name }}</span>
    </div>
    <p v-if="!ready" class="muted">请先在顶部选择下载实例。</p>
    <template v-else-if="driver">
      <p v-if="currentPath" class="muted disk-path">
        <code>{{ currentPath }}</code>
      </p>
      <p v-if="page?.shared" class="muted">多个组学任务共用此目录，当前仅可浏览。</p>
      <div class="task-file-actions">
        <form class="task-file-actions" role="search" @submit.prevent="applySearch">
          <input
            v-model="searchInput"
            type="search"
            maxlength="255"
            aria-label="搜索当前目录"
            placeholder="搜索当前目录"
          />
          <button type="submit" :disabled="deleting">搜索</button>
        </form>
        <button v-if="result?.error" type="button" @click="reopen">重新读取</button>
        <button
          v-if="canDelete(selected)"
          type="button"
          class="danger"
          @click="confirmDelete(selected)"
        >
          删除所选文件
        </button>
      </div>
      <p v-if="message" role="status">{{ message }}</p>
      <p v-if="result?.error" class="form-error" role="alert">{{ result.error }}</p>
      <VueFinder
        :key="finderVersion"
        :id="'dataset-files-' + endpoint.split('/').at(-2)"
        locale="zhCN"
        :driver="driver"
        :config="config"
        :features="features"
        :context-menu-items="menu"
        @path-change="followDirectory"
        @select="selected = $event"
      />
      <div v-if="page" class="task-file-footer">
        <span class="muted">{{ page.directories }} 个目录，{{ page.files }} 个文件</span>
        <ListPagination
          v-if="(currentQuery && history.length) || page.next_cursor"
          label="目录分页"
          :previous="currentQuery && !!history.length"
          :next="!!page.next_cursor"
          :busy="deleting"
          @change="turnPage"
        >
          第 {{ currentQuery ? history.length + 1 : 1 }} 页
        </ListPagination>
      </div>
    </template>
    <WorkspaceDialog
      v-if="targets.length"
      open
      title="删除文件"
      :busy="deleting"
      @close="targets = []"
    >
      <p>从「{{ instances.name }}」删除这 {{ targets.length }} 个文件？</p>
      <ul>
        <li v-for="item in targets" :key="item.path" class="disk-path">{{ item.basename }}</li>
      </ul>
      <p v-if="deleteError" class="form-error" role="alert">{{ deleteError }}</p>
      <button type="button" class="danger" :disabled="deleting || !page" @click="deleteFiles">
        {{ deleting ? '正在删除…' : '确认删除' }}
      </button>
    </WorkspaceDialog>
  </section>
</template>

<style scoped>
.disk-path {
  overflow-wrap: anywhere;
}
.task-file-actions,
.task-file-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}
.task-file-actions {
  margin-bottom: 0.35rem;
}
.task-file-footer {
  justify-content: space-between;
  margin-top: 0.75rem;
}
:deep(.vuefinder__main__relative) {
  min-height: 24rem;
}
</style>
