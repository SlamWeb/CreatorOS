import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { Navigate, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ApiError, studioApi } from "../api/client";
import type { CreatorDirectoryItem, ProducerSkillItem, TopicView } from "../api/types";
import type { RemovalStatus } from "../api/workspaceLifecycle";
import { ErrorState, LoadingState } from "../components/PageState";
import { useAgentChat } from "../features/agent/chatHostContext";
import { useWorkInbox } from "../components/TaskInbox";
import { AccountNavigator } from "../components/AccountNavigator";
import { WorkspaceDialog } from "../components/WorkspaceDialog";
import { SeriesWorkspace } from "../features/series/SeriesWorkspace";
import { useSeriesOperationNavigation } from "../features/series/useSeriesOperationNavigation";
import { useWorkspaceNavigation } from "../features/workspace/useWorkspaceNavigation";
import { useCreatorDirectory } from "../api/useCreatorDirectory";
import { refreshWorkspace, workspaceSeriesOptions } from "../features/workspace/workspaceData";
import { WorkspaceRemoval } from "../features/workspace/WorkspaceRemoval";
import "./workspace.css";

const SkillInspector = lazy(() => import("../components/SkillInspector").then(module => ({ default: module.SkillInspector })));
const AccountAnalytics = lazy(() => import("../components/AccountAnalytics").then(module => ({ default: module.AccountAnalytics })));
const MediaCollections = lazy(() => import("../components/MediaCollections").then(module => ({ default: module.MediaCollections })));
const CreatorSkillLibrary = lazy(() => import("../components/SkillLibrary").then(module => ({ default: module.CreatorSkillLibrary })));
const SeriesPlaylist = lazy(() => import("../features/series/SeriesPlaylist").then(module => ({ default: module.SeriesPlaylist })));
const WorkspaceRecovery = lazy(() => import("../features/workspace/WorkspaceRecovery").then(module => ({ default: module.WorkspaceRecovery })));

export function WorkspaceRedirect() {
  const { seriesId } = useParams();
  const [params] = useSearchParams();
  const next = new URLSearchParams(params);
  if (seriesId) next.set("series", seriesId);
  return <Navigate to={`/?${next.toString()}`} replace />;
}

export function WorkspacePage() {
  const client = useQueryClient();
  const inbox = useWorkInbox();
  const creators = useCreatorDirectory({ retryOnMount: false });
  const seriesAll = useQuery(workspaceSeriesOptions);
  const [routeParams] = useSearchParams();
  const routeSeries = seriesAll.data?.find(item => item.id === routeParams.get("series"));
  const routeCreatorId = routeParams.get("creator") ?? routeSeries?.creator_id
    ?? (!routeParams.has("series") ? creators.items[0]?.id ?? null : null);
  const directoryCreator = creators.items.find(item => item.id === routeCreatorId);
  const needsCreatorDetail = !!routeCreatorId && creators.isSuccess && !directoryCreator;
  const targetCreator = useQuery({ queryKey: ["creator", routeCreatorId], queryFn: ({ signal }) => studioApi.creator(routeCreatorId!, signal),
    enabled: needsCreatorDetail, staleTime: 5_000, retry: false });
  const verifiedDetail = needsCreatorDetail && targetCreator.isSuccess && targetCreator.data.id === routeCreatorId ? targetCreator.data : undefined;
  const accountVerified = !routeCreatorId || (creators.isSuccess && !!directoryCreator) || !!verifiedDetail;
  const accountArchived = verifiedDetail?.is_active === false;
  const accountMissing = needsCreatorDetail && targetCreator.isError && targetCreator.error instanceof ApiError && targetCreator.error.status === 404;
  const accounts = useMemo(() => {
    if (verifiedDetail && !accountArchived) return [...creators.items, verifiedDetail];
    return creators.items;
  }, [creators.items, verifiedDetail, accountArchived]);
  const [accountDraft, setAccountDraft] = useState<{ name: string; handle: string } | null>(null);
  const [accountRemoval, setAccountRemoval] = useState<CreatorDirectoryItem | null>(null);
  const [accountRemovalNotice, setAccountRemovalNotice] = useState("");
  const [seriesDraft, setSeriesDraft] = useState<{ name: string; creatorId: string | null } | null>(null);
  const chat = useAgentChat();
  const [inspectedSkill, setInspectedSkill] = useState<{
    skill: ProducerSkillItem; creatorId?: string; seriesId?: string; accountName?: string;
  } | null>(null);
  const viewedSkill = useRef<string | null>(null);
  const { params, setParams, scopedCreatorId, account, series, accountSeries,
    selectAccount, selectSeries, completeAssignment, accountDeleted, seriesDeleted } =
    useWorkspaceNavigation(creators.data ? accounts : undefined, seriesAll.data, accountVerified);
  useSeriesOperationNavigation(completeAssignment, seriesDeleted);
  // Remember only a validated series per account; explicit old links always win.
  useEffect(() => {
    if (!account || !series || series.creator_id !== account.id) return;
    try { sessionStorage.setItem(`creatoros:last-series:${account.id}`, series.id); } catch { /* Optional preference. */ }
  }, [account?.id, series?.id, series?.creator_id]);
  useEffect(() => {
    if (!account || params.has("series") || !accountSeries.length || accountMissing) return;
    const view = params.get("view");
    // Existing account-level collection links must continue to resolve unchanged.
    if (["data", "skills", "bgm"].includes(view ?? "") || params.has("collection") || params.has("collection_topic")) return;
    let remembered: string | null = null;
    try { remembered = sessionStorage.getItem(`creatoros:last-series:${account.id}`); } catch { /* Optional preference. */ }
    const selected = accountSeries.find(item => item.id === remembered) ?? accountSeries[0];
    setParams(previous => {
      if (previous.has("series") || (previous.get("creator") && previous.get("creator") !== account.id)) return previous;
      const next = new URLSearchParams(previous);
      next.set("creator", account.id); next.set("series", selected.id);
      return next;
    }, { replace: true });
  }, [account?.id, accountSeries, accountMissing, params, setParams]);
  useEffect(() => {
    if (!inspectedSkill) { viewedSkill.current = null; return; }
    if (inbox.data && viewedSkill.current !== inspectedSkill.skill.id) {
      viewedSkill.current = inspectedSkill.skill.id;
      inbox.markObjectSeen("skill", inspectedSkill.skill.id);
    }
  }, [inspectedSkill?.skill.id, inbox.data]);
  const refresh = () => refreshWorkspace(client);

  const createAccount = useMutation({
    retry: false,
    mutationFn: (input: { name: string; handle: string }) => studioApi.createCreator({ display_name: input.name, account_handle: input.handle || undefined }),
    onSuccess: async result => {
      setAccountDraft(null);
      await refresh();
      selectAccount(result.id, true);
      if (chat.isOpen) chat.open({ creatorId: result.id, accountName: result.display_name });
    },
  });

  const deleteAccount = useMutation({
    retry: false,
    mutationFn: ({ target, status }: { target: CreatorDirectoryItem; status: RemovalStatus }) => studioApi.deleteCreator(target.id, status),
    onSuccess: async (result, { target }) => {
      setAccountRemoval(null);
      setAccountRemovalNotice(result.status === "deleted" ? `已永久删除「${target.display_name}」。` : `已从工作区移出「${target.display_name}」。`);
      accountDeleted(target.id);
      await Promise.all([refresh(), client.invalidateQueries({ queryKey: ["creator", target.id] }), client.invalidateQueries({ queryKey: ["run"] })]);
    },
    onError: (_, { target }) => client.invalidateQueries({ queryKey: ["workspace-removal", "creators", target.id] }),
  });

  const createSeries = useMutation({
    retry: false,
    mutationFn: (input: { name: string; creatorId: string | null }) => studioApi.composeSeries(
      { name: input.name, description: "", audience: "", creator_id: input.creatorId, request_id: crypto.randomUUID().replaceAll("-", "") },
    ),
    onSuccess: async (result) => { setSeriesDraft(null); await refresh(); selectSeries(result.series.id, result.series.creator_id); },
  });

  const workspaceLoading = creators.isPending || (seriesAll.isPending && !routeCreatorId && params.has("series"))
    || (needsCreatorDetail && targetCreator.isPending);
  const workspaceError = creators.isError || seriesAll.isError
    ? { message: (creators.error ?? seriesAll.error)?.message ?? "读取失败", retry: () => void Promise.all([creators.refetch(), seriesAll.refetch()]) }
    : needsCreatorDetail && targetCreator.isError && !accountMissing
      ? { message: `读取当前账号失败：${targetCreator.error.message}`, retry: () => void targetCreator.refetch() }
      : needsCreatorDetail && targetCreator.isSuccess && !verifiedDetail
        ? { message: "读取当前账号失败：返回账号与请求不一致。", retry: () => void targetCreator.refetch() }
        : null;
  if (params.get("view") === "bgm") return <Navigate to="/bgm" replace />;
  if (workspaceLoading && !inspectedSkill) return <LoadingState label="正在读取…" />;
  if (workspaceError && !inspectedSkill) return <ErrorState message={workspaceError.message} onRetry={workspaceError.retry} />;

  const allSeries = seriesAll.data ?? [];
  const seriesId = series?.id ?? null;
  const requestedView = params.get("view") ?? "content";
  const shownView = ["content", "data", "materials", "skills", "playlist"].includes(requestedView) ? requestedView : "content";
  const setRecovery = (open: boolean) => setParams(previous => {
    const next = new URLSearchParams(previous);
    if (open) next.set("recovery", "1"); else next.delete("recovery");
    return next;
  }, { replace: !open });
  const scopeUnavailable = !!inspectedSkill?.creatorId && (workspaceLoading || !!workspaceError || creators.isFetching
    || !accountVerified || account?.id !== inspectedSkill.creatorId);
  const inspectSkill = (skill: ProducerSkillItem) => setInspectedSkill({ skill, creatorId: account?.id,
    seriesId: shownView === "content" ? series?.id : undefined, accountName: account?.display_name });

  const discuss = (title: string, topic?: TopicView) => {
    chat.open({ creatorId: account?.id ?? null, accountName: account?.display_name, draftSeed: `我们讨论一下选题「${title}」。`,
      ...(topic ? { contextTarget: { series_id: topic.series_id, topic_id: topic.id,
        ...(topic.existing_run_id ? { run_id: topic.existing_run_id } : {}) }, contextTitle: title } : {}) });
  };
  const beginNewAccount = () => { createAccount.reset(); setAccountDraft({ name: "", handle: "" }); };
  const beginNewSeries = () => {
    if (accountArchived || (routeCreatorId && !accountVerified)) return;
    if (!accounts.length) { beginNewAccount(); return; }
    createSeries.reset();
    setSeriesDraft({ name: "", creatorId: scopedCreatorId });
  };

  return <div className={`workspace${chat.isOpen ? " chat-open" : ""}`}>
    {workspaceLoading ? <LoadingState label="正在读取…" /> : workspaceError
      ? <ErrorState message={workspaceError.message} onRetry={workspaceError.retry} /> : <>
    <div className="workspace-main">
      <AccountNavigator accounts={accounts} account={account} series={accountArchived ? [] : accountSeries} selectedSeriesId={seriesId}
        accountsLoading={creators.isFetching} accountsIncomplete={creators.isError} onRetryAccounts={() => void creators.refetch()}
        unassigned={allSeries.filter(item => item.creator_id === null)} onSelectAccount={id => selectAccount(id, true)} onSelectSeries={id => selectSeries(id)}
        onCreateAccount={beginNewAccount} onCreateSeries={beginNewSeries}
        createSeriesDisabled={seriesAll.isPending || accountArchived || (!!routeCreatorId && !accountVerified)}
        hasUnseen={id => inbox.hasUnseen("series", id)}
        onRemove={() => { if (!account) return; deleteAccount.reset(); setAccountRemovalNotice(""); setAccountRemoval(account); }}
        onRecovery={() => setRecovery(true)} shownView={shownView}
        onViewChange={view => setParams(previous => { const next = new URLSearchParams(previous); if (view === "content") next.delete("view"); else next.set("view", view); return next; })} />
      {accountRemovalNotice && <p role="status">{accountRemovalNotice}</p>}
      {!seriesAll.isPending && !accountArchived && params.has("series") && !series && <div className="form-error" role="alert"><p>栏目不存在或不属于当前账号，请重新选择栏目。</p><button className="text-link" type="button" onClick={() => setRecovery(true)}>查看已移出的栏目</button></div>}
      {accountArchived ? <p role="status">账号「{verifiedDetail?.display_name}」已从工作区移出。你可以在「已移出的账号与栏目」中查看历史或恢复。</p> :
        (accountMissing || params.has("creator") && !account) && <p className="form-error" role="alert">账号不存在，请从账号切换中重新选择。</p>}
      {series && shownView === "materials" && <h1 className="workspace-visually-hidden">{series.name}</h1>}
      {series && !accountArchived && ["content", "materials", "playlist"].includes(shownView) && <nav className="series-view-tabs" aria-label="栏目工作区">
        <button type="button" aria-pressed={shownView === "content"} onClick={() => setParams(previous => { const next = new URLSearchParams(previous); next.delete("view"); next.delete("collection"); next.delete("collection_topic"); return next; })}>作品</button>
        {account && <button type="button" aria-pressed={shownView === "materials"} onClick={() => setParams(previous => { const next = new URLSearchParams(previous); next.set("view", "materials"); return next; })}>素材</button>}
        {account && <button type="button" aria-pressed={shownView === "playlist"} onClick={() => setParams(previous => { const next = new URLSearchParams(previous); next.set("view", "playlist"); next.delete("collection"); next.delete("collection_topic"); return next; })}>歌单</button>}
      </nav>}
      <Suspense fallback={<LoadingState label="正在读取工作区…" />}>
      {account && series && shownView === "playlist" ? <SeriesPlaylist key={series.id} seriesId={series.id} name={series.name} /> :
        account && shownView === "skills" ? <CreatorSkillLibrary key={account.id} creatorId={account.id} onInspect={inspectSkill} /> :
        account && shownView === "materials" ? <MediaCollections key={`${account.id}:${series?.id ?? "account"}`} creatorId={account.id} seriesId={series?.id} /> :
        account && shownView === "data" ? <AccountAnalytics key={account.id} creatorId={account.id} /> :
        seriesAll.isPending && !accountArchived && !accountMissing ? <LoadingState label="正在读取栏目…" /> :
        !series && !accountSeries.length && !accountMissing && (!params.has("creator") || account) ? <section className="workspace-empty" aria-label="空工作区">
          <h2>{account ? "这个账号还没有栏目" : "还没有账号"}</h2>
          <button type="button" className="button button-primary" onClick={beginNewSeries}>{account ? "新建栏目" : "新建账号"}</button>
        </section> : null}
      </Suspense>
      {series && shownView === "content" && (!routeCreatorId || account) && <SeriesWorkspace key={series.id} series={series}
        accounts={accounts.map(a => ({ id: a.id, name: a.display_name }))}
        onInspectSkill={inspectSkill} onDiscuss={discuss} />}
    </div>
    {accountRemoval && account?.id === accountRemoval.id && <WorkspaceDialog title="删除或移出账号" busy={deleteAccount.isPending} onClose={() => setAccountRemoval(null)}>
      <WorkspaceRemoval key={accountRemoval.id} type="creators" id={accountRemoval.id} name={accountRemoval.display_name} busy={deleteAccount.isPending}
        error={deleteAccount.error?.message} onConfirm={status => deleteAccount.mutate({ target: accountRemoval, status })}
        onCancel={() => setAccountRemoval(null)} />
    </WorkspaceDialog>}
    {params.has("recovery") && <Suspense fallback={<LoadingState label="正在读取移出的工作区…" />}>
      <WorkspaceRecovery accounts={accounts} selectedCreator={directoryCreator ?? verifiedDetail} onClose={() => setRecovery(false)} />
    </Suspense>}
    {accountDraft && <WorkspaceDialog title="新建账号" busy={createAccount.isPending} onClose={() => setAccountDraft(null)}>
      <form className="workspace-create-form" onSubmit={event => {
        event.preventDefault();
        if (accountDraft.name.trim() && !createAccount.isPending) createAccount.mutate({ name: accountDraft.name.trim(), handle: accountDraft.handle.trim() });
      }}>
        <label>账号名称<input required maxLength={120} data-initial-focus value={accountDraft.name} aria-label="新账号名称"
          disabled={createAccount.isPending} onChange={event => setAccountDraft({ ...accountDraft, name: event.target.value })} /></label>
        <label>账号标识（可选）<input maxLength={160} value={accountDraft.handle} aria-label="新账号标识"
          disabled={createAccount.isPending} onChange={event => setAccountDraft({ ...accountDraft, handle: event.target.value })} /></label>
        {createAccount.isError && <p className="form-error" role="alert">{createAccount.error.message}</p>}
        <div className="workspace-dialog-actions"><button className="button button-secondary" type="button" disabled={createAccount.isPending} onClick={() => setAccountDraft(null)}>取消</button>
          <button className="button button-primary" disabled={createAccount.isPending || !accountDraft.name.trim()}>{createAccount.isPending ? "创建中…" : "创建"}</button></div>
      </form>
    </WorkspaceDialog>}
    {seriesDraft && <WorkspaceDialog title="新建栏目" busy={createSeries.isPending} onClose={() => setSeriesDraft(null)}>
      <p className="workspace-create-owner">所属账号：<strong>{accounts.find(item => item.id === seriesDraft.creatorId)?.display_name ?? "未分配"}</strong></p>
      <form className="workspace-create-form" onSubmit={event => {
        event.preventDefault();
        if (seriesDraft.name.trim() && !createSeries.isPending) createSeries.mutate({ name: seriesDraft.name.trim(), creatorId: seriesDraft.creatorId });
      }}>
        <label>栏目名称<input required maxLength={120} data-initial-focus value={seriesDraft.name} aria-label="新栏目名称"
          disabled={createSeries.isPending} onChange={event => setSeriesDraft({ ...seriesDraft, name: event.target.value })} /></label>
        {createSeries.isError && <p className="form-error" role="alert">{createSeries.error.message}</p>}
        <div className="workspace-dialog-actions"><button className="button button-secondary" type="button" disabled={createSeries.isPending} onClick={() => setSeriesDraft(null)}>取消</button>
          <button className="button button-primary" disabled={createSeries.isPending || !seriesDraft.name.trim()}>{createSeries.isPending ? "创建中…" : "创建"}</button></div>
      </form>
    </WorkspaceDialog>}
    </>}
    {inspectedSkill && <Suspense fallback={<LoadingState label="正在读取 Skill…" />}>
      <SkillInspector key={`${inspectedSkill.creatorId ?? "library"}:${inspectedSkill.skill.id}`} skill={inspectedSkill.skill} onClose={() => setInspectedSkill(null)}
      editContext={{ creatorId: inspectedSkill.creatorId, seriesId: inspectedSkill.seriesId }} scopeUnavailable={scopeUnavailable}
      onScopeRetry={routeCreatorId === inspectedSkill.creatorId
        ? () => void (needsCreatorDetail ? targetCreator.refetch() : creators.refetch()) : undefined}
      onAgentEdit={!scopeUnavailable && inspectedSkill.creatorId ? prompt => {
        setInspectedSkill(null); chat.open({ creatorId: inspectedSkill.creatorId!, accountName: inspectedSkill.accountName, draftSeed: prompt });
      } : undefined} />
    </Suspense>}
  </div>;
}
