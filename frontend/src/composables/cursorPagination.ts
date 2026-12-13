import type { Ref } from 'vue';

export function useCursorPagination(cursor: Ref<string | null>, history: Ref<Array<string | null>>) {
  function reset() {
    cursor.value = null;
    history.value = [];
  }

  function move(next: boolean, nextCursor?: string | null) {
    if (next) {
      if (!nextCursor) return false;
      history.value.push(cursor.value);
      cursor.value = nextCursor;
    } else {
      if (!history.value.length) return false;
      cursor.value = history.value.pop() ?? null;
    }
    return true;
  }

  return { move, reset };
}
