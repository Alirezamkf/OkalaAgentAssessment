import { useCallback, useEffect, useMemo, useReducer, useRef } from "react";
import {
  fetchTechnicalDiagnostics,
  fetchTechnicalHealth,
  TechnicalApiError,
  type DiagnosticsQuery,
  type TechnicalApiErrorKind,
} from "@/services/technical";
import {
  initialTechnicalOpsState,
  queryKey,
  technicalOpsReducer,
} from "@/lib/technicalOps";

function errorKind(error: unknown): TechnicalApiErrorKind {
  if (error instanceof TechnicalApiError) return error.kind;
  return "network";
}

/**
 * Drives the Technical Support dashboard's two live requests.
 *
 * - Health and diagnostics load independently, so one failing never hides the
 *   other's result.
 * - A manual refresh re-runs both.
 * - Changing filters or the page cancels the in-flight diagnostics request and
 *   starts a new one; a response for an older request is discarded by the
 *   reducer, so a slow reply cannot overwrite newer filter results.
 * - There is no automatic polling. A diagnostics read runs live health probes
 *   on the Backend and can itself record an availability transition, so it is
 *   only fetched on mount, on filter/page change, and on explicit refresh.
 */
export function useTechnicalOps() {
  const [state, dispatch] = useReducer(technicalOpsReducer, initialTechnicalOpsState);

  const healthRequestId = useRef(0);
  const eventsRequestId = useRef(0);
  const healthController = useRef<AbortController | null>(null);
  const eventsController = useRef<AbortController | null>(null);
  const lastLoadedQueryKey = useRef<string | null>(null);

  const loadHealth = useCallback(() => {
    healthController.current?.abort();
    const controller = new AbortController();
    healthController.current = controller;
    const requestId = ++healthRequestId.current;
    dispatch({ type: "health/request", requestId });

    void fetchTechnicalHealth(controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        dispatch({
          type: "health/success",
          requestId,
          data,
          at: new Date().toISOString(),
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        dispatch({ type: "health/failure", requestId, error: errorKind(error) });
      });
  }, []);

  const loadEvents = useCallback((query: DiagnosticsQuery) => {
    eventsController.current?.abort();
    const controller = new AbortController();
    eventsController.current = controller;
    const requestId = ++eventsRequestId.current;
    dispatch({ type: "events/request", requestId });

    void fetchTechnicalDiagnostics(query, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        dispatch({
          type: "events/success",
          requestId,
          query,
          page: data.events,
          at: new Date().toISOString(),
        });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        dispatch({
          type: "events/failure",
          requestId,
          query,
          error: errorKind(error),
        });
      });
  }, []);

  // Initial load of both endpoints, once.
  useEffect(() => {
    loadHealth();
    const initialQuery = initialTechnicalOpsState.events.query;
    lastLoadedQueryKey.current = queryKey(initialQuery);
    loadEvents(initialQuery);
    return () => {
      healthController.current?.abort();
      eventsController.current?.abort();
    };
  }, [loadHealth, loadEvents]);

  // Re-run diagnostics only when the query actually changes.
  const activeQueryKey = queryKey(state.events.query);
  const activeQuery = state.events.query;
  useEffect(() => {
    if (lastLoadedQueryKey.current === activeQueryKey) return;
    lastLoadedQueryKey.current = activeQueryKey;
    loadEvents(activeQuery);
  }, [activeQueryKey, activeQuery, loadEvents]);

  const refresh = useCallback(() => {
    loadHealth();
    loadEvents(state.events.query);
  }, [loadHealth, loadEvents, state.events.query]);

  const setFilters = useCallback((filters: DiagnosticsQuery) => {
    dispatch({ type: "events/setFilters", filters });
  }, []);

  const setPage = useCallback((offset: number) => {
    dispatch({ type: "events/setPage", offset });
  }, []);

  const isRefreshing = state.health.refreshing || state.events.refreshing;

  return useMemo(
    () => ({
      state,
      refresh,
      setFilters,
      setPage,
      isRefreshing,
    }),
    [state, refresh, setFilters, setPage, isRefreshing],
  );
}
