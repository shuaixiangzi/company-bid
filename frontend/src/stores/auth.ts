import { computed, ref } from 'vue';
import { api, setUnauthorizedHandler } from '@/api/client';
import type { AuthUser } from '@/api/types';

const currentUser = ref<AuthUser | null>(null);
const initialized = ref(false);
const loading = ref(false);
let bootstrapPromise: Promise<AuthUser | null> | null = null;

export function useAuth() {
  const isAuthenticated = computed(() => currentUser.value !== null);
  const isSuperadmin = computed(() => currentUser.value?.role === 'superadmin');

  async function bootstrap(force = false): Promise<AuthUser | null> {
    if (initialized.value && !force) {
      return currentUser.value;
    }
    if (bootstrapPromise && !force) {
      return bootstrapPromise;
    }
    loading.value = true;
    bootstrapPromise = api
      .me()
      .then((user) => {
        currentUser.value = user;
        return user;
      })
      .catch(() => {
        currentUser.value = null;
        return null;
      })
      .finally(() => {
        initialized.value = true;
        loading.value = false;
        bootstrapPromise = null;
      });
    return bootstrapPromise;
  }

  async function login(username: string, password: string): Promise<AuthUser> {
    const user = await api.login(username, password);
    currentUser.value = user;
    initialized.value = true;
    return user;
  }

  async function logout(): Promise<void> {
    try {
      await api.logout();
    } finally {
      currentUser.value = null;
      initialized.value = true;
    }
  }

  function clearSession(): void {
    currentUser.value = null;
  }

  return {
    user: currentUser,
    initialized,
    loading,
    isAuthenticated,
    isSuperadmin,
    bootstrap,
    login,
    logout,
    clearSession,
  };
}

export function bindUnauthorizedRedirect(onExpire: () => void): void {
  setUnauthorizedHandler(() => {
    currentUser.value = null;
    onExpire();
  });
}
