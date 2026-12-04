import DJCApplication
import DJCDomain
import Foundation
import Observation

@MainActor
@Observable
final class LibraryStore {
    enum Phase {
        case idle
        case loading(String)
        case loaded
        case failed(String)
    }

    @ObservationIgnored weak var undoManager: UndoManager? {
        didSet { if oldValue !== undoManager { clearLibraryUndo(in: oldValue) } }
    }
    /// ⌘Z 단계 목록(덱·태그·재생 목록·합치기·재생 기록이 한 차례로 건다, 컨실 2라운드 A). 맨 위 단계만 판정한다(`UndoSteps`)
    let undoSteps = UndoSteps()
    /// 태그 초안(평점·곡 색 포함)을 고친 곡을 알린다(덱에 올린 곡이면 자동 저장이 덱 편집으로 기다린다, #295 리뷰 F6)
    @ObservationIgnored var onTagDraftsEdited: ((Set<String>) -> Void)?
    /// 합치기·재생 기록을 rekordbox에 쓴 횟수: 그 전에 건 그 종류의 ⌘Z 단계는 저장 뒤 되돌리지 않는다(R12, 맨 위가 되면 메뉴가 꺼진다)
    @ObservationIgnored var mergeWriteGeneration = 0
    @ObservationIgnored var historyWriteGeneration = 0
    /// ⌘Z 맨 위 단계를 판정해도 되는지: 쓰는 중이거나 쓴 뒤 다시 읽기가 끝나지 않았거나(rekordbox 값이 아직 옛 사본) 미룬 ⌘Z가 있으면 아니다
    var undoSettled: Bool {
        !libraryBusy && lockedTracks.isEmpty && writtenAwaitingReload.isEmpty && !draftWriteReadPending && tagsWrittenAwaitingReload.isEmpty
            && playlists.playlistEditsAwaitingReload.isEmpty && !playlists.isEditBlocked && pendingUndo.isEmpty
    }
    /// 저장 뒤 다시 읽고 쓰기 잠금이 모두 풀린 때: 맨 위 ⌘Z 단계가 되돌릴 수 없게 됐으면 기록을 비워 메뉴를 끈다(아래 단계는 차례가 오면 판정한다)
    func settleUndo() { undoSteps.settle(undoManager) }
    /// ⌘Z 기록을 비웠거나 미룬 ⌘Z가 무효라 실행하지 않은 이유(#295 E6). 저장 알림을 덮지 않는 알림으로 한 번 알린다
    static var undoClearedText: String { String(ui: "저장한 뒤라 되돌릴 수 없는 편집이 있어 실행 취소 기록을 비웠으니 필요하면 다시 편집하세요") }
    /// 라이브러리 쪽 ⌘Z 기록을 모두 지운다(복원·곡 넣기처럼 통째로 잠그는 쓰기, 그 밖의 다시 읽기)
    func clearLibraryUndo(in manager: UndoManager? = nil) {
        let manager = manager ?? undoManager
        undoSteps.removeAll(.library, from: manager)
        manager?.removeAllActions(withTarget: self)
        pendingUndo.removeAll()
        playlists.forgetWrittenSteps()
    }
    /// 실행할 수 없는 ⌘Z(맨 위 단계·미룬 ⌘Z): ⌘Z 기록과 미뤄 둔 ⌘Z 요청을 모두 비우고(아래 다른 편집을 실행하지 않는다) 이유를 한 번 알린다(#295 E6).
    /// 저장 알림을 덮지 않는다(`notify`)
    func refuseUndo() {
        undoSteps.removeAll(from: undoManager)
        pendingUndo.removeAll()
        playlists.forgetWrittenSteps()
        notifyUndoCleared()
    }
    /// ⌘Z 기록을 비운 이유를 알린다(맨 위 단계를 실행할 수 없어 `UndoSteps`가 비웠을 때도)
    func notifyUndoCleared() {
        notify(.notice(text: Self.undoClearedText, kind: .warning))
    }
    /// rekordbox 라이브러리 위치(읽기 출처·쓰기 대상·스냅샷·백업·초안 폴더). 조립 지점이 실행 인자·환경을 한 번 풀어 준다.
    @ObservationIgnored let location: LibraryLocation
    /// 라이브러리 유스케이스(읽기·초안 지켜보기 …). 조립 지점이 포트로 만들어 준다. 이 화면 모델은 포트를 직접 부르지 않고 유스케이스만 부른다
    /// (초안 저장 큐·스냅샷·파일은 모두 유스케이스 뒤에 있다).
    @ObservationIgnored let useCases: LibraryUseCases
    /// 곡 목록 미리 보기 파형 그림(목록 칸이 나눠 쓴다). 원자료는 유스케이스(`useCases.previews`)로 읽는다
    @ObservationIgnored let previewImages: PreviewWaveformCache
    /// 곡 목록·중복 후보의 앨범아트 썸네일(목록 칸이 나눠 쓴다). 그림은 유스케이스(`useCases.artwork`)로 읽는다
    @ObservationIgnored let thumbnails: Thumbnails
    /// rekordbox 환경설정에 한 번 지정하는 연동 XML 파일("XML 만들기"가 늘 이 파일에 쓴다)
    var linkedXMLFile: URL { useCases.linkedXML }
    /// 이번 실행에서 저장을 맡긴 태그 초안 곡(저장 실패를 이 저장소 것만 본다, `LibraryStore+DraftIndex`)
    @ObservationIgnored private(set) var tagSaveAttempts: Set<String> = []
    var mergeDrafts: [DuplicateMergeDraft] = [] { didSet { pendingInputsChanged() } }
    var backupDirectory: URL { location.backupDirectory }
    /// 쓰기·복원 대상 rekordbox DB와 분석 파일 뿌리(사본이면 그 share). 앱은 라이브 라이브러리, 시험은 합성 사본을 준다.
    /// 복원은 늘 이 DB로 되돌린다(#182: 대상 없이 되돌려 시험이 실제 라이브러리를 덮었다).
    var rekordboxDatabase: URL { location.database }
    var rekordboxShareRoot: URL? { location.shareRoot }
    /// 분석 파일·그림을 찾을 share 뿌리(쓰기 대상과 같은 곳). 정하지 않았으면 위치 값의 rekordbox 폴더
    var shareRoot: URL { rekordboxShareRoot ?? location.liveShare }
    private(set) var hasWriteBackup = false
    /// 읽은 사본으로 미리 본 rekordbox 쓰기 막힘(#327, 판정은 읽기 흐름). nil이면 막힘이 없거나 아직 모른다.
    /// 상태 줄 쓰기 상태만 읽는다. 표시만 바꾼다: 쓸지 말지는 이 값을 보지 않고 쓰기 판단·관문이 정한다
    var writeBlock: LibraryWriteBlock?

    func refreshWriteBackups() {
        hasWriteBackup = useCases.hasWriteBackup(in: backupDirectory)
    }

    /// 창 알림과 쓰기 결과의 기록(활동 기록 창, #296)
    let activityLog: ActivityLog
    @ObservationIgnored var feedback: AppFeedback
    @ObservationIgnored var writeTask: Task<Void, Never>?
    /// 엔진의 차례를 받아 지금 쓰기를 실행하는 작업(미리 보기 포함). 차례를 기다리는 다른 쓰기 작업은 아니다
    @ObservationIgnored var previewingWriteTask: Task<Void, Never>?
    /// 자동 저장이 지금 쓰는 쓰기 하나만 취소하고 true(자동 저장이 쓰는 중이 아니면 false). 엔진을 붙인 조립 지점이 건다.
    /// 인자는 사용자가 [취소]·Esc로 멈췄는지(앱 종료는 false)
    @ObservationIgnored var cancelAutoWrite: (@MainActor (_ byUser: Bool) -> Bool)?
    /// 자동 저장 엔진이 아직 디스크에 남기지 못한 기록 저장(없으면 nil). 앱을 끄는 길이 끝나기를 기다린다. 엔진을 붙인 조립 지점이 건다
    @ObservationIgnored var pendingAutoRecordSave: (@MainActor () -> Task<Void, Never>?)?
    @ObservationIgnored var previewWarmTask: Task<Void, Never>?

    /// - Parameter byUser: 사용자가 [취소]·Esc로 멈췄다(기본). 앱 종료가 멈추는 것은 false: 자동 저장 판을 취소한 것으로 남기지 않는다
    func cancelWritePreparation(byUser: Bool = true) {
        guard writeStage?.cancellable == true else { return }
        // 지금 미리 보기를 실행하는 쓰기 하나에만 전달한다: 엔진의 차례를 받은 수동 쓰기 작업이거나, 자동 저장이 쓰는 쓰기다.
        // 엔진 차례를 기다리는 다른 쓰기 작업(보관한 저장·곡 메뉴의 바로 넣기 등)은 취소 대상으로 등록되지 않았으므로 건드리지 않는다
        if let task = previewingWriteTask { return task.cancel() }
        _ = cancelAutoWrite?(byUser)
    }

    @ObservationIgnored let settings: SettingsStore
    var commentPreset: CommentPreset {
        didSet {
            guard commentPreset != oldValue else { return }
            settings.commentPreset = commentPreset
            refreshCommentRule()
        }
    }
    var commentRuleEnabled: Bool { commentPreset.rule != nil }
    /// 설정 '스트리밍 곡 숨기기'. 곡 목록·곡 수에 보이는 것만 바꾼다. 라이브러리에서 읽은 곡(`rows`)·초안·재생 목록 편집·쓰기 내용은 그대로다.
    var hideStreaming: Bool {
        didSet {
            guard hideStreaming != oldValue else { return }
            settings.set(SettingKeys.hideStreaming, hideStreaming)
            applyStreamingVisibility()
        }
    }
    /// 실험실 '인텔리전트 재생 목록 보기'(#68). 켜면 인텔리전트 목록의 조건을 계산해 읽기 전용으로 보인다. 끄면(기본) 계산하지 않고,
    /// 사이드바·곡 목록·편집은 이 기능이 없던 때와 같다. 켜고 끄면 다시 읽지 않고 사이드바를 바로 바꾼다(`PlaylistEditStore+Smart`).
    var showSmartPlaylists: Bool {
        didSet {
            guard showSmartPlaylists != oldValue else { return }
            settings.set(SettingKeys.labSmartPlaylists, showSmartPlaylists)
            playlists.refreshPlaylists()
        }
    }
    /// 지금 보는 목록에서 '스트리밍 곡 숨기기' 때문에 뺀 줄 수. 0이 아니면 보이는 줄 번호가 목록 순서와 다르니 끌어 옮기지 않는다.
    /// (고치는 곳: `LibraryStore+List`)
    private(set) var streamingHiddenInView = 0
    /// 목록이 검색·필터 때문에 비었을 때, 숨긴 스트리밍 줄 가운데 같은 검색·필터에 맞는 줄 수(#348). 0이 아니면 빈 목록 안내가 [스트리밍 곡 보이기]를 바로 내놓는다.
    /// 보이는 줄이 있거나 검색·필터가 없으면 따지지 않고 0이다. (고치는 곳: `LibraryStore+List`)
    private(set) var streamingHiddenMatching = 0
    /// 지금 보는 목록에서 숨긴 줄(`streamingHiddenMatching`을 셀 때만 읽는다)
    @ObservationIgnored private(set) var hiddenStreamingRows: [TrackRow] = []
    /// 지금 보는 목록에서 숨긴 줄의 ID(재생 기록의 반복 행처럼 곡 ID와 다른 줄 ID도 선택에서 뺀다)
    @ObservationIgnored private(set) var hiddenStreamingRowIDs: Set<TrackRow.ID> = []

    /// 실제 구현(초안 파일·스냅샷·위치)은 조립 지점(`AppComposition.live`)이 고른다. 시험은 `LibraryStore.test(…)`로 만든다.
    /// rekordbox 쓰기는 이 저장소가 하지 않는다: 조립 지점이 만든 반영 세션(`ReflectionSession`)이 이 저장소의 상태를 읽고 결과를 알린다.
    /// - Parameter launch: 개발용 실행 인자(`--select`·`--add-files`)
    init(settings: SettingsStore, location: LibraryLocation, useCases: LibraryUseCases, activityLog: ActivityLog,
         feedback: AppFeedback = AppFeedback(), launch: LibraryLaunchOptions = LibraryLaunchOptions()) {
        self.settings = settings
        self.commentPreset = settings.commentPreset
        self.hideStreaming = settings.value(SettingKeys.hideStreaming)
        self.showSmartPlaylists = settings.value(SettingKeys.labSmartPlaylists)
        self.location = location
        self.useCases = useCases
        previewImages = PreviewWaveformCache(previews: useCases.previews)
        thumbnails = Thumbnails(artwork: useCases.artwork)
        self.activityLog = activityLog
        self.feedback = feedback
        self.launch = launch
        readFlow = LibraryReadFlow(loader: useCases.load, location: location)
        // 자가 테스트·측정·캡처 실행은 읽을 사본이 없어도 자동으로 읽지 않는다(그 상태에 기대는 캡처 장면이 있다)
        readFlow.readsOnFirstRun = launch.readsOnFirstRun
        music = MusicLibraryStore(readFlow: readFlow)
        readFlow.screen = readScreen
        music.host = musicHost
        refreshWriteBackups()
        playlists.loadRecentPlaylists()
        playlists.loadPlaylistImports()
        undoSteps.isSettled = { [weak self] in self?.undoSettled ?? false }
        undoSteps.onCleared = { [weak self] in
            self?.playlists.forgetWrittenSteps()
            self?.notifyUndoCleared()
        }
    }

    var phase: Phase = .idle
    private(set) var rows: [TrackRow] = []
    private(set) var report: LibraryReport?
    private(set) var snapshotURL: URL?
    private(set) var previewRevision = 0
    /// 표에 보이는 줄. 필터·검색·정렬이 바뀔 때만 다시 계산한다(그릴 때마다 계산하지 않는다).
    private(set) var displayRows: [TrackRow] = []
    private(set) var duplicateGroups: [LibraryRecords.DuplicateGroup] = []
    private(set) var displayDuplicateGroups: [LibraryRecords.DuplicateGroup] = []
    private(set) var filterCounts: [LibraryFilter: Int] = [:]
    /// 마지막 파일 확인 결과(#126). 연결되지 않은 외장 디스크는 머리 줄 상태 표시가 알린다.
    private(set) var missingFiles = MissingFiles()
    private(set) var isCheckingFiles = false
    /// 마지막으로 시작한 파일 확인. 시험은 이것을 기다린다
    @ObservationIgnored private(set) var missingFileTask: Task<Void, Never>?
    /// 지난 확인에서 없던 경로. 다시 읽은 직후 확인이 끝날 때까지 이것으로 표시해 개수가 0으로 깜빡이지 않게 한다.
    @ObservationIgnored private var missingPathCache: Set<String> = []
    var isLoading: Bool { if case .loading = phase { true } else { false } }

    var sidebar: SidebarItem = .filter(.all) {
        didSet {
            // 다른 곳(메뉴·만들기·지운 뒤)이 고른 것을 정하면 여러 개 고르기는 그 하나로 돌아간다
            if !isSelectingSidebar, sidebarSelection != [sidebar] { sidebarSelection = [sidebar] }
            guard sidebar != oldValue else { return }
            // 고른 재생 기록이 접힌 연·월 안에 있으면 펼친다
            if case let .history(id) = sidebar { history.revealHistory(id) }
            // 플레이리스트는 rekordbox 순서가 기본, 필터는 임포트 최신순이 기본.
            suppressRefresh = true
            switch sidebar {
            case .playlist, .itunesPlaylist, .history, .duplicates, .staged, .pending, .usb: sortOrder = []
            case .filter:
                if case .filter = oldValue {} else { sortOrder = [KeyPathComparator(\TrackRow.importedOn, order: .reverse)] }
            }
            suppressRefresh = false
            refreshBase()
        }
    }
    /// 사이드바에서 함께 고른 항목(⌘·⇧ 클릭, #261). 늘 `sidebar`(곡 목록이 보이는 마지막에 고른 항목)를 든다.
    /// 여럿을 고르는 규칙은 사이드바 화면 모델(`PlaylistSidebarModel.select`)이 정하고 `selectSidebar`로 넣는다
    private(set) var sidebarSelection: Set<SidebarItem> = [.filter(.all)]
    @ObservationIgnored private var isSelectingSidebar = false

    /// 여러 항목을 고르고 그중 `primary`의 곡을 보인다(`items`는 `primary`를 든다)
    func selectSidebar(_ items: Set<SidebarItem>, showing primary: SidebarItem) {
        isSelectingSidebar = true
        defer { isSelectingSidebar = false }
        sidebar = primary
        let items = items.union([primary])
        if sidebarSelection != items { sidebarSelection = items }
    }

    /// 같은 고르기를 다시 알린다. 사이드바 목록이 빈 고르기를 보냈을 때 강조를 되살린다(받지 않으면 화면만 비어 어긋난다)
    /// 같은 값을 넣으면 관찰 알림이 나가지 않아 바뀐 것으로 알린다
    func reassertSidebarSelection() {
        withMutation(keyPath: \.sidebarSelection) {}
    }
    /// Music(iTunes) 표시 상태와 동기화 창(기능 조각, `MusicLibraryStore`). `let`이라 관찰하지 않는다: 화면은 조각의 값을 읽는다
    let music: MusicLibraryStore
    var isITunesSelection: Bool { if case .itunesPlaylist = sidebar { true } else { false } }
    /// USB 목록을 보는 중(읽기 전용: 편집·쓰기·끌기·덱 불러오기를 막는다)
    var isUsbSelection: Bool { if case .usb = sidebar { true } else { false } }
    /// 사이드바 USB 절(앱이 붙인다. 시험·캡처에서는 없다)
    var usb: UsbStore? {
        didSet {
            usb?.onChange = { [weak self] in self?.usbChanged() }
            // 붙이거나 뗄 때 USB 쓰기·초안 편집 흐름을 한 번 만든다. 흐름은 이 스토어를 약하게 잡는다(스토어가 흐름을 들고 있으므로)
            let host = WeakUsbWriteHost(self)
            usbCoordinator = usb.map { UsbWriteCoordinator(usb: $0, host: host, service: $0.writeService) }
            usbEdits = usb.map { UsbEditActions(usb: $0, host: host, undoManager: { [weak self] in self?.undoManager }) }
        }
    }
    /// USB 쓰기·초안 편집 흐름. `usb`를 붙이거나 뗄 때만 바뀐다
    private(set) var usbCoordinator: UsbWriteCoordinator?
    private(set) var usbEdits: UsbEditActions?
    /// 곡 목록에서 USB 곡을 끄는 동안 그 볼륨키(#240). 사이드바 USB 줄이 같은 USB의 목록만 받으려고 본다(놓기 판정은 끈 내용을 미리 읽지 못한다)
    @ObservationIgnored var usbDragVolume: String?
    /// 재생 목록 상태와 초안 편집(기능 조각, `PlaylistEditStore`). 조각이 핵심(곡·사이드바·설정·되돌리기)을 붙들어 처음 쓸 때 만든다
    /// (init 끝에서 최근 목록·연결 기록을 읽을 때). 관찰하지 않는다: 화면은 조각의 값을 읽는다
    @ObservationIgnored private(set) lazy var playlists = PlaylistEditStore(library: self)
    /// 읽지 못해 옮겨 보관한 초안 파일 안내(#174)의 창 알림. 떠 있는 동안 더 옮기면 그 알림의 수를 더한다
    @ObservationIgnored var damagedDraftToast: AppToast.ID?
    @ObservationIgnored var damagedDraftCount = 0
    @ObservationIgnored var damagedStagedList = false
    /// 스냅샷 곡·추가한 곡 어디에도 이어지지 않는 초안이 있는 곡(#175). 쓰기 대기 목록에서 보여 주고 고른 것만 버린다.
    var unlinkedDraftUUIDs: Set<String> = []
    /// 개발용 실행 인자(처음 읽은 뒤 한 번 곡을 고르거나 곡을 추가한다)
    @ObservationIgnored let launch: LibraryLaunchOptions
    /// 재생 기록 상태와 USB 기록 보존 연결(기능 조각, `HistoryStore`). 조각이 핵심(곡·사이드바·알림·되돌리기)을 붙들어 처음 쓸 때 만든다.
    /// 관찰하지 않는다: 화면은 조각의 값을 읽는다
    @ObservationIgnored private(set) lazy var history = HistoryStore(library: self, archive: useCases.histories)

    var search = "" { didSet { if search != oldValue { refreshFiltered() } } }
    /// 마지막으로 거를 때 본 저장 대기 검색 값(곡 UUID별, #376). 태그 초안이 바뀌었을 때 검색 결과가 달라질 수 있는지 가른다(검색어가 있을 때만 갱신한다)
    @ObservationIgnored var searchedDraftEdits: [String: TrackSearch.DraftEdits] = [:]
    /// 검색·필터로 목록을 다시 거른 횟수(시험이 초안 변경마다 목록을 다시 거르지 않는지 센다)
    @ObservationIgnored private(set) var filterRefreshCount = 0
    func countFilterRefresh() { filterRefreshCount += 1 }
    var sortOrder = [KeyPathComparator(\TrackRow.importedOn, order: .reverse)] {
        didSet { if !suppressRefresh { refreshBase() } }
    }
    /// 목록에서 고른 곡(포커스). 덱은 따라가지 않는다: 덱에 올리기는 불러오기 명령(`loadToDeck`)으로만 한다(#93).
    var selection: Set<TrackRow.ID> = []
    /// 덱에 곡을 올리거나(nil이면 내리기) 새로 읽은 값으로 맞춘다. 덱과 잇는 곳은 여기 하나다.
    var onLoadToDeck: ((TrackRow?) -> Void)?
    /// 덱의 곡을 다른 곡으로 바꿔도 되는지(Flip 기록을 버리기 전에 묻는다). false면 올리지 않는다.
    @ObservationIgnored var confirmDeckReplacement: ((TrackRow) -> Bool)?
    /// 덱이 이 곡을 받지 않는지(CDJ에 LINK로 실려 있는 곡, #278). 받지 않으면 덱이 까닭을 알리고 덱 곡 ID도 바꾸지 않는다
    @ObservationIgnored var deckRefuses: ((TrackRow) -> Bool)?
    /// rekordbox에 쓰는 동안 CDJ가 덱의 곡을 실었다. 쓰기가 끝나면 덱에서 내린다(쓰는 동안은 덱을 바꾸지 않는다, #278)
    @ObservationIgnored var unloadsDeckAfterWrite = false
    /// 스냅샷을 새로 읽었을 때(USB 갱신 상태의 로컬 짝짓기 키를 다시 읽는다)
    @ObservationIgnored var onSnapshotLoaded: ((URL) -> Void)?
    /// 연동 안내 창(#315)을 연다. 메뉴·결과 줄 링크·Apple Music 가져오기 창이 같은 입구를 쓴다(조립 지점이 실제 창을 잇는다. 없으면 열지 않는다)
    @ObservationIgnored var showIntegrationGuide: ((IntegrationGuide.Topic) -> Void)?
    var allowsLibrarySync: (() -> Bool)?
    private(set) var isSynchronizingLibrary = false
    var canSynchronizeLibrary: Bool { !isLoading && !isSynchronizingLibrary && !libraryBusy && (allowsLibrarySync?() ?? true) }
    /// 덱에 올린 곡(ContentID, 추가한 곡은 djc- ID). 목록의 덱 표시와 새로 읽을 때 덱을 맞추는 데 쓴다.
    private(set) var deckTrackID: String?

    /// 초안 상태(메모리). 표의 ✎ 표시는 디스크를 다시 읽지 않고 이것으로 계산한다.
    var tagDrafts: [String: TagDraft] = [:] { didSet { pendingInputsChanged(); tagDraftsChangedForSearch() } }
    /// 태그 편집 조각(인스펙터·태그 시트·목록 칸·덱 제안 줄). 위 태그 초안을 바꾼다. 조각이 이 핵심을 붙들어야 해서 처음 쓸 때 만든다(관찰하지 않는다).
    @ObservationIgnored private(set) lazy var tags = TagEditStore(library: self)
    /// 그림 초안(곡 UUID별, 그림 바이트 없이). 그림 사본은 `ArtworkDraftStore`에 있다(#66).
    var artworkDrafts: [String: ArtworkDraft] = [:] { didSet { pendingInputsChanged() } }
    /// 곡의 살아 있는 그림 파일 행(ContentID별). 그림 초안의 base로 쓴다(스냅샷에서 읽음).
    @ObservationIgnored var artworkFileRows: [String: [ArtworkFileRow]] = [:]
    /// rekordbox 곡 색 목록(이름·순서, #65). 라이브러리에서 읽지 못하면 rekordbox 기본 여덟 색이다.
    var trackColors: [TrackColor] = TrackColor.rekordboxDefaults
    /// 목록 필터(#65·#351): 평점·곡 색 여러 개·BPM 범위·키·장르. 조건끼리 AND이고 rekordbox 값(초안 전)으로 거른다(정렬과 같다).
    /// 판정은 `DJCDomain`의 `TrackFilter` 한 곳이다(CLI `djc search --bpm/--key`와 같다). 뷰는 조건마다 아래 값으로 고친다.
    var filter = TrackFilter() { didSet { if filter != oldValue { refreshFiltered() } } }
    /// 평점이 이 별 수 이상(0이면 끔)
    var minimumRating: Int {
        get { filter.minimumRating }
        set { filter.minimumRating = newValue }
    }
    /// 고른 곡 색 번호(비면 끔)
    var colorFilters: Set<String> {
        get { filter.colorIDs }
        set { filter.colorIDs = newValue }
    }
    var isAttributeFiltered: Bool { !filter.isEmpty }
    /// 그림 초안을 고친 횟수. 백그라운드 읽기 사이에 고쳤으면 읽은 초안 대신 디스크를 다시 읽는다.
    @ObservationIgnored var artworkChangeCount = 0
    @ObservationIgnored var recoveryMemoryInput: ((String, DraftRecoveryKind) -> RecoveryDraft?)?
    @ObservationIgnored var onDraftRecovered: ((RecoveryDraft, TrackRow?, BeatGrid?) -> Void)?
    var isRecoveringDraft = false
    /// 열려 있는 막힌 초안 복구 시트(#232). 메인 창(`ContentView`)과 곡 편집 창이 `anchor`에 맞는 쪽에서 띄운다.
    var recoverySheet: RecoverySheetModel?
    /// 복구가 rekordbox 사본을 읽은 횟수(시험이 시트 하나가 줄마다 사본을 뜨지 않는지 센다)
    @ObservationIgnored var recoverySnapshotReads = 0
    /// CDJ 큐 편집(#280)을 받은 차례대로 하나씩 얹는 줄의 끝
    @ObservationIgnored var linkCueTail: Task<Void, Never>?
    /// LINK로 내어 주는 큐를 바꿀 곡(rekordbox 곡 ID)과 지금 큐(#281). LINK가 연결된 동안만 받는다(`isLinkServing`)
    @ObservationIgnored var onLinkCuesChanged: ((_ contentID: String, _ cues: [Cue]) -> Void)?
    @ObservationIgnored var isLinkServing: () -> Bool = { false }
    private(set) var cueDraftUUIDs: Set<String> = [] { didSet { pendingInputsChanged() } }
    private(set) var gridDraftUUIDs: Set<String> = [] { didSet { pendingInputsChanged() } }
    private(set) var gainDraftUUIDs: Set<String> = [] { didSet { pendingInputsChanged() } }
    private(set) var editedUUIDs: Set<String> = []

    var rowsByID: [TrackRow.ID: TrackRow] = [:]
    var rowsByUUID: [String: TrackRow] = [:] { didSet { pendingInputsChanged() } }

    /// 추가한 곡·그리드 일괄 추정·XML 내보내기(기능 조각, `TrackStagingStore`). 조각이 핵심(곡·사이드바·선택·초안 표시)을 붙들어 처음 쓸 때 만든다.
    /// 관찰하지 않는다: 화면은 조각의 값을 읽는다
    @ObservationIgnored private(set) lazy var staging = TrackStagingStore(library: self)
    /// 덱에 올린 곡과 그 그리드 초안을 덱에서 바꿨는지(가져오기가 덱 곡의 그리드 초안을 덱에 넘길지 정한다)
    @ObservationIgnored var deckGridDraftState: (() -> (uuid: String, hasChanges: Bool)?)?
    /// 가져온 그리드 초안을 덱이 받아 저장한다. 받지 못하면(덱에서 고쳤거나 다른 곡) false.
    @ObservationIgnored var adoptImportedGridDraft: ((GridDraft) -> Bool)?
    /// 마지막으로 내보낸 반영 묶음(가져온 뒤 검증 대기). 앱을 다시 켜면 유스케이스가 남긴 묶음을 읽는다(`ExportXML.verifyReflection`)
    var reflectionBatch: ReflectionXMLBatch?
    /// 이번 실행에서 rekordbox에 쓴 마지막 백업
    var lastWriteBackup: URL?
    /// detail 아래쪽에 뜨는 알림(rekordbox 반영 완료 등). 띄우고 닫기는 `showToast`·`dismissToast`로만 한다(띄운 알림은 모두 활동 기록에 남는다, #296)
    private(set) var toast: AppToast? {
        didSet {
            if let toast { feedback.announce(AppMessage(kind: toast.kind, text: toast.text)) }
        }
    }

    /// 창 알림을 띄우고 활동 기록에 남긴다.
    func showToast(_ toast: AppToast) {
        present(toast, entry: activityLog.record(toast))
    }

    /// 쓰기 결과 알림을 띄우고 결과(전체 내용·백업 위치)를 활동 기록에 남긴다.
    func showToast(_ toast: AppToast, for result: WriteResult) {
        present(toast, entry: activityLog.record(result))
    }

    /// 알림을 닫는다. `id`를 주면 그 알림이 아직 떠 있을 때만 닫는다(그 사이 뜬 새 알림은 두고).
    func dismissToast(_ id: AppToast.ID? = nil) {
        guard let toast, id == nil || toast.id == id else { return }
        self.toast = nil
    }

    /// 사용자가 누른 일의 결과가 아닌 안내(읽기·저장 실패, 손상 파일, 검증 결과 등)를 띄운다. 목록 위 줄이던 안내다(#307).
    /// 떠 있는 알림이 경고·실패이거나 단추가 있으면 덮지 않고 활동 기록에만 남긴다(상태 줄의 읽지 않은 수에 든다, #298).
    /// `updating`이 아직 떠 있는 알림이면 그 알림과 기록 항목을 새 내용으로 고친다(같은 안내의 수를 더할 때).
    /// - Returns: 띄운 알림. 띄우지 못했으면 nil
    @discardableResult
    func notify(_ toast: AppToast, updating previous: AppToast.ID? = nil) -> AppToast.ID? {
        if let previous, let current = self.toast, current.id == previous {
            present(toast, entry: activityLog.record(toast, replacing: current.activityID))
            return toast.id
        }
        guard canReplaceToast else {
            activityLog.record(toast, shown: false)
            // 화면에 띄우지 못해도 VoiceOver로는 알린다
            feedback.announce(AppMessage(kind: toast.kind, text: toast.text))
            return nil
        }
        showToast(toast)
        return toast.id
    }

    /// 읽을 때마다 다시 구하는 상태 안내의 출처
    enum StateNotice: Hashable { case importCheck, reflectionCheck }

    /// 읽을 때마다 다시 구하는 상태 안내(가져온 곡 확인·XML 반영 확인)는 내용이 바뀔 때만 알린다.
    /// 바뀌지 않은 상태가 읽을 때마다 새 알림과 읽지 않은 경고로 쌓이지 않게 한다(#307). `toast`가 nil이면 상태가 풀렸다
    func notifyState(_ source: StateNotice, _ toast: AppToast?) {
        guard let toast else { stateNotices[source] = nil; return }
        guard stateNotices[source] != toast.text else { return }
        stateNotices[source] = toast.text
        notify(toast)
    }

    /// 지금 알림을 덮어도 되는지: 없거나, 곧 사라지는 성공 알림(되돌리기·동작 단추 없음)일 때만.
    /// 사용자가 누르지 않은 알림(읽기 실패·자동 저장 결과 등)이 이 값으로 덮을지 정한다
    var canReplaceToast: Bool {
        guard let toast else { return true }
        return toast.kind == .success && toast.undoBackup == nil && toast.action == nil
    }

    /// 기록을 보관하지 못했거나 지난 기록을 읽지 못했으면 알림에도 덧붙인다(앱을 닫기 전에 내용을 복사하게).
    private func present(_ toast: AppToast, entry: ActivityEntry.ID) {
        var toast = toast
        toast.activityID = entry
        if let error = activityLog.toastNote() {
            if toast.kind == .success { toast.kind = .warning }
            toast.detail = [toast.detail, error].compactMap { $0 }.joined(separator: "\n")
        }
        self.toast = toast
    }
    /// rekordbox 쓰기 단계 안내(있으면 창 전체를 덮어 조작을 막는다. 확인 창이 떠 있는 동안은 nil)
    var writeStage: WriteStage?
    /// rekordbox 쓰기를 시작한 횟수(자동 시점 스냅샷이 뜨는 동안 쓰기가 끼어들었는지 본다, #228)
    @ObservationIgnored private(set) var rekordboxWriteCount = 0
    /// rekordbox에 쓰거나 되돌리는 중(미리 보기 포함). 아래 세 값의 원천이다. 읽는 쪽은 이 값 대신 용도에 맞는 값을 읽는다(#301).
    /// 이 값을 직접 읽는 곳은 시작·끝 전이(`didSet`)와 용도별 값 셋뿐이다.
    var isWritingRekordbox = false {
        didSet {
            // 시작 횟수와 끝난 뒤 백업 확인은 libraryBusy, ⌘Z 기록 비우기와 덱 내리기는 editsFrozen이 하는 일이다.
            if isWritingRekordbox, !oldValue { rekordboxWriteCount += 1 }
            // 통째로 잠그는 쓰기(복원·곡 넣기/빼기·iTunes 동기화)만 ⌘Z 기록을 지운다. 초안 쓰기 뒤 ⌘Z는 지금 rekordbox 값 위의 역편집이 된다(R12)
            if isWritingRekordbox, !isTrackScopedWrite { clearLibraryUndo() }
            // 쓰기·되돌리기 실패 때도 백업이 남거나 정리될 수 있다.
            if oldValue && !isWritingRekordbox { refreshWriteBackups() }
            if oldValue && !isWritingRekordbox, unloadsDeckAfterWrite { unloadDeckForCDJ() }
        }
    }
    /// 라이브러리 내부 배타: 읽기·복원·USB·iTunes·자동 시점 스냅샷·재생 목록 복구·곡 추가 목록이 쓰기와 겹치지 않게 막는다. 초안 파일 잠금(flock)도 이 동안 든다.
    /// 판단이 어려운 자리는 이 값을 읽는다(편집 잠금만 풀 때 잘못 풀리지 않게). 재생 목록·재생 기록 편집은 이 값이 아니라
    /// `playlists.isEditBlocked`가 가른다: 초안 쓰기가 재생 목록 단계를 얼려 둔 동안(#402)만 받는다.
    var libraryBusy: Bool { isWritingRekordbox }
    /// 통째 편집 잠금: 덱 큐·그리드·게인, 태그·그림 편집, 키 입력, ⌘Z 기록, 덱 재생·곡 올리기를 막는다.
    /// 초안을 쓰는 동안(`isTrackScopedWrite`)은 걸지 않는다. 그때는 `isEditLocked(_:)`가 쓰는 곡만 막는다(R21).
    var editsFrozen: Bool { isWritingRekordbox && !isTrackScopedWrite }
    /// 초안을 쓰는 중(쓰기 포트 `WriteLock.setDraftWriting`): 쓰는 곡 집합이 비어도(재생 목록·재생 기록만 쓰는 묶음) 곡 단위 쓰기다.
    /// 복원·곡 넣기·빼기·iTunes 동기화는 이 표시를 켜지 않아 통째로 잠근다.
    private(set) var isDraftWrite = false
    /// 곡 단위로 쓰는 중인가: 초안을 쓰거나 쓰는 곡이 정해져 있다. 통째 편집 잠금과 창 덮개를 걸지 않는다.
    var isTrackScopedWrite: Bool { isDraftWrite || !lockedTracks.isEmpty }
    func setDraftWriting(_ writing: Bool) { isDraftWrite = writing }
    /// 곡 단위 편집 잠금(R21): 쓰는 묶음에 든 곡. 이 곡의 편집만 막고 덱 재생·사이드바·목록·다른 곡 편집은 그대로다.
    /// 쓰기 포트(`WriteLock.setTracks`)가 쓰기 시작 전에 정하고 쓰기가 끝나면 비운다. 비어 있지 않으면 곡 단위로 쓰는 중이라 창 덮개를 띄우지 않고 편집 잠금을 통째로 걸지 않는다.
    /// 복원·곡 넣기·빼기·iTunes 동기화는 비어 있어 통째로 잠근다. 재생 목록만 쓰는 묶음은 곡이 없어도 `isDraftWrite`라 곡 단위 쓰기다.
    private(set) var lockedTracks: Set<String> = [] {
        didSet {
            guard lockedTracks != oldValue else { return }
            onLockedTracks?(lockedTracks)
            pendingUndo.flush()
            settleUndo()
        }
    }
    /// 이 곡의 편집을 막는지: 통째 편집 잠금이거나 쓰는 묶음에 든다. 곡 편집(덱·태그·그림·목록 칸)이 읽는다.
    func isEditLocked(_ trackUUID: String) -> Bool { editsFrozen || lockedTracks.contains(trackUUID) }
    /// 쓰는 동안 창 전체를 덮는 진행 카드를 띄울지. 곡 단위로 쓰는 동안에는 단계만 알리고 덮지 않는다(R21). 종료 기다림 안내는 따로 뜬다.
    var showsWriteOverlay: Bool { writeStage != nil && !isTrackScopedWrite }
    /// 곡 단위로 쓰는 동안 취소할 수 있는 단계(사본 만들기·음량 재기)인지. 덮개 대신 상태 줄 칩이 단계와 [취소]를 보이고(`ReflectionStatusModel.preparingStage`)
    /// 보이는 [취소]가 Esc도 받는다. 취소할 수 없는 단계의 진행도 상태 줄이 보인다.
    var showsWriteProgressChip: Bool { isWritingRekordbox && isTrackScopedWrite && writeStage?.cancellable == true }
    func setLockedTracks(_ uuids: Set<String>) { lockedTracks = uuids }
    /// 태그 ⌘Z 단계가 가리키는 곡의 기준이 바뀐 횟수(곡별). 저장한 곡·기준값이 옮겨진 곡의 단계는 건너뛰어 옛 기준의 초안을 되살리지 않는다.
    /// 저장 뒤 읽기가 다른 곡의 ⌘Z 기록까지 지우지 않게 하려고, 기록을 통째로 지우는 대신 곡별로 무효로 만든다.
    @ObservationIgnored var tagUndoGeneration: [String: Int] = [:]
    func invalidateTagUndo<S: Sequence>(_ uuids: S) where S.Element == String {
        for uuid in uuids { tagUndoGeneration[uuid, default: 0] += 1 }
    }
    /// 태그를 rekordbox에 쓴 횟수(곡별, R12). 단계를 만든 뒤 늘었으면 그 곡의 ⌘Z는 지금 rekordbox 값 위의 역편집이 된다(`TagUndo`)
    @ObservationIgnored var tagWriteGeneration: [String: Int] = [:]
    func noteTagsWritten<S: Sequence>(_ uuids: S) where S.Element == String {
        for uuid in uuids { tagWriteGeneration[uuid, default: 0] += 1 }
    }
    /// 쓰는 동안 누른 ⌘Z 요청 줄(덱·태그·재생 목록 공통, 컨실 S6·O3). 잠금이 풀리거나 쓴 뒤 다시 읽으면 앞에서부터 실행한다
    let pendingUndo = PendingUndoRequests()
    /// 이 곡의 태그 ⌘Z를 지금 실행하지 않고 미룰지: 쓰는 중이거나 쓴 뒤 새 rekordbox 값을 아직 다시 읽지 못했다(컨실 S5·G4)
    func defersTagUndo(_ uuid: String) -> Bool { isEditLocked(uuid) || tagsWrittenAwaitingReload.contains(uuid) }
    /// 태그를 rekordbox에 썼지만 아직 새 사본으로 다시 읽지 못한 곡(다음 성공한 초안 쓰기 뒤 읽기가 쓴 횟수를 올린다)
    @ObservationIgnored var tagsWrittenAwaitingReload: Set<String> = []
    /// 저장 뒤 ⌘Z가 여러 곡의 역편집을 만들었다(R12): 자동 저장이 한 번에 전부 쓰거나 전부 쓰지 않게 대기열에 넣는다(조립 지점이 엔진에 잇는다)
    @ObservationIgnored var onUndoAfterSave: ((ReflectionUndoEdit) -> Void)?
    /// 곡 단위 잠금이 바뀌었다(덱 쪽 복사본을 맞춘다, `connectWriteLocks`)
    var onLockedTracks: ((Set<String>) -> Void)?
    /// 쓰기 잠금을 덱에 잇는다: 통째 잠금은 재생도 멈추고(`editsFrozen`), 곡 단위 잠금은 그 곡의 편집만 막는다(`lockedTracks`).
    /// 앱 조립 지점과 시험이 같은 연결을 쓴다.
    func connectWriteLocks(to deck: DeckModel) {
        // 쓰는 동안 누른 ⌘Z 요청은 덱과 라이브러리가 한 줄로 누른 차례를 지킨다(컨실 O3)
        deck.pendingUndo = pendingUndo
        // ⌘Z 단계도 한 목록에 건 차례대로 둔다: 맨 위가 덱이든 태그·재생 목록이든 같은 규칙으로 판정한다(컨실 2라운드 A)
        deck.undoSteps = undoSteps
        undoSteps.isSettled = { [weak self, weak deck] in (self?.undoSettled ?? false) && (deck?.undoSettled ?? true) }
        onWriteLock = { [weak deck] in deck?.editsFrozen = $0 }
        onLockedTracks = { [weak deck] in deck?.lockedTracks = $0 }
        onWrittenAwaitingReload = { [weak deck] in deck?.writePending = $0 }
        onRekordboxWritten = { [weak deck, weak self] uuids in
            // 처음부터 다시 불러오지 않고 초안·그리드·게인만 새 rekordbox 값으로 맞춘다(소리·파형은 그대로).
            // 쓴 큐의 새 ID를 함께 넘겨 덱이 같은 큐에 같은 ID를 잇는다(저장 뒤 ⌘Z, R12)
            guard let deck, let uuid = deck.row?.track.uuid, uuids.contains(uuid) else { return }
            deck.refreshAfterWrite(self?.rowsByUUID[uuid], cueIDs: self?.writtenCueIDs[uuid] ?? [:])
        }
    }
    /// 종료 판단: 앱 끄기와 업데이트 설치를 미룬다(`writeActivity`의 rekordbox 단계, #300).
    var quitBlocked: Bool { isWritingRekordbox }
    /// 쓰는 동안 든 재생 목록 초안 파일 잠금을 푸는 함수(#260)
    @ObservationIgnored var playlistDraftUnlock: (@Sendable () -> Void)?
    /// 쓰는 동안 덱 큐 편집을 잠근다
    var onWriteLock: ((Bool) -> Void)?
    /// 쓰기·복원 확인 창이 떠 있다(잠금은 걸려 있고 아직 쓰지 않았다). 종료 판정이 단계를 가른다(#300)
    var isAwaitingConfirmation = false
    /// 쓰기가 실패해 복원까지 실패한 경고창이 떠 있다. 이 창을 확인하기 전에는 앱을 끄지 않는다(#300)
    var isAwaitingAcknowledgement = false
    /// Mac을 끄는 중(로그아웃·재시작·전원 끔). 새 rekordbox 쓰기를 시작하지 않는다(#300)
    var isPoweringOff = false
    /// 종료를 기다리는 중(「rekordbox에 쓰는 중… 끝나면 종료합니다」)
    let quitWait = QuitWaitModel()
    /// rekordbox에 쓰거나 되돌린 곡(UUID). 덱이 그 곡이면 다시 읽는다. 새 스냅샷을 읽은 뒤에만 부른다(#175).
    var onRekordboxWritten: ((Set<String>) -> Void)?
    /// 쓴 큐의 새 rekordbox ID(곡 → 초안 큐 ID → 새 큐 ID, #405). 다시 읽은 뒤 덱에 넘기고 지운다
    @ObservationIgnored var writtenCueIDs: [String: [String: String]] = [:]
    /// 성공한 라이브러리 읽기 수(쓰기 뒤 다시 읽기가 실제로 끝났는지 본다)
    @ObservationIgnored private(set) var completedLoadCount = 0
    /// 라이브러리를 읽을 때마다(성공) 라이브러리 곡·추가한 곡의 음원 경로를 받는다. 앱은 조립 지점이 캐시 정리를 붙인다(시험은 없다).
    @ObservationIgnored var onLibraryLoaded: ((Set<String>) -> Void)?
    /// rekordbox에 쓰거나 되돌렸지만 아직 새 스냅샷으로 다시 읽지 못한 곡. 다음 읽기가 성공하면 덱에 알린다.
    /// 덱은 이 집합의 곡을 새 스냅샷을 받아 새 기준값을 적용할 때까지 편집하지 못한다(다시 읽기에 실패해도 다음 성공한 읽기까지, `onWrittenAwaitingReload`).
    @ObservationIgnored var writtenAwaitingReload: Set<String> = [] {
        didSet { if writtenAwaitingReload != oldValue { onWrittenAwaitingReload?(writtenAwaitingReload) } }
    }
    @ObservationIgnored var onWrittenAwaitingReload: ((Set<String>) -> Void)?
    /// 초안 쓰기 뒤 읽기 대기: 초안을 쓴 뒤 다시 읽기를 시작했고 아직 성공한 읽기가 없다. 읽기가 실패해 쓰기 잠금·초안 쓰기 표시가 먼저 꺼져도,
    /// 다음에 성공한 읽기(창을 다시 활성화한 자동 읽기 포함)가 다른 곡의 ⌘Z 기록을 지우지 않게 한다. 재생 목록·재생 기록만 쓴 경우도 같다.
    @ObservationIgnored var draftWriteReadPending = false
    /// 종료를 기다리느라 쓴 뒤 다시 읽기를 미뤘다(#305). 종료를 취소하면 한 번 이어서 읽는다. 읽은 뒤 알릴 곡·쌓을 편집은 위 값들이 들고 있다.
    @ObservationIgnored var reloadPostponedForQuit = false
    /// 마지막 쓰기·복원은 끝났지만 뒤따른 일(초안 정리·다시 읽기·복원 충돌)에 남은 경고. 쓰기 결과와 나눠 알린다.
    @ObservationIgnored var writeFollowUp: [String] = []

    /// 큐 초안이 있는 곡의 (핫큐, 메모리 큐) 개수. 목록 숫자는 반영 전에도 초안 기준으로 보여 준다.
    var draftCueCounts: [String: CueCounts] = [:]
    var draftPreviewCues: [String: [PreviewCueMark]] = [:]

    /// 큐·그리드·게인·태그·앨범아트·합치기 초안이 있는 곡(태그도 반영하면 rekordbox 곡 정보에 쓴다).
    /// 입력이 바뀐 뒤 처음 읽을 때 한 번 만들고 그 뒤는 캐시를 돌려준다(#129: 초안 600곡이면 읽을 때마다 수백 ms였다, #324).
    var pendingUUIDs: Set<String> { pending.uuids }
    /// 반영 대기 중인 rekordbox 곡 수(추가한 곡 제외)
    var pendingLibraryCount: Int { pending.libraryCount }
    /// 사이드바 'rekordbox 쓰기 대기' 배지: 쓸 곡 수 + 쓰기 대기 재생 기록 수(#43). 재생 목록 초안은 목록 구역 머리에 따로 알린다
    /// 상태 줄 칩과 Dock 배지도 이 값을 읽는다(화면마다 다른 수가 나오지 않게 한 곳에서 센다, #324).
    var pendingWriteCount: Int { pendingLibraryCount + history.pendingHistories.count }

    /// 쓰기 대기 곡 집합과 추가한 곡을 뺀 곡 수. 입력(초안 여섯 종류와 곡 목록)이 바뀌면 낡은 것으로 보고 다음 읽기에서 다시 만든다.
    private struct PendingSnapshot {
        var uuids: Set<String>
        var libraryCount: Int
    }
    @ObservationIgnored private var pendingCache: PendingSnapshot?
    /// 입력이 바뀔 때마다 오른다. 읽는 쪽은 이 값을 읽어 캐시를 읽을 때도 입력 변화를 지켜본다
    private var pendingRevision = 0
    /// 합집합을 만든 횟수(시험이 읽기마다 새로 만들지 않는지 센다)
    @ObservationIgnored private(set) var pendingRebuildCount = 0

    /// 입력이 바뀔 때마다 부른다. 여기서는 낡았다고 표시만 한다(바뀔 때마다 합집합을 만들지 않는다)
    private func pendingInputsChanged() {
        pendingCache = nil
        pendingRevision &+= 1
    }

    private var pending: PendingSnapshot {
        _ = pendingRevision
        if let pendingCache { return pendingCache }
        pendingRebuildCount += 1
        var uuids = Set<String>()
        uuids.reserveCapacity(cueDraftUUIDs.count + gridDraftUUIDs.count + gainDraftUUIDs.count + tagDrafts.count + artworkDrafts.count)
        uuids.formUnion(cueDraftUUIDs)
        uuids.formUnion(gridDraftUUIDs)
        uuids.formUnion(gainDraftUUIDs)
        uuids.formUnion(tagDrafts.keys)
        uuids.formUnion(artworkDrafts.keys)
        for merge in mergeDrafts {
            for member in merge.members { uuids.insert(member.trackUUID) }
        }
        var libraryCount = 0
        for uuid in uuids {
            if let row = rowsByUUID[uuid], !row.isStaged { libraryCount += 1 }
        }
        let snapshot = PendingSnapshot(uuids: uuids, libraryCount: libraryCount)
        pendingCache = snapshot
        return snapshot
    }

    /// 백그라운드 추정이 초안을 저장했을 때(덱이 같은 곡을 보고 있으면 다시 읽게)
    var onGridDraftSaved: ((String) -> Void)?
    var onCueDraftsReloaded: (([String: CueDraft]) -> Void)?
    /// 마지막으로 읽은 초안 파일 수정 시각(바깥 변경 확인이 같으면 다시 읽지 않는다)
    @ObservationIgnored private(set) var draftFileStamps: [String: Date]?
    /// 바깥 초안 확인 순번(늦게 끝난 확인이 새 확인을 덮지 않게)과 초안 표시를 메모리에서 고친 횟수
    @ObservationIgnored var externalDraftRefreshCount = 0
    @ObservationIgnored var draftMarkRevision = 0

    /// 필터·플레이리스트·정렬까지 적용한 줄(검색 전). 검색은 이 순서를 그대로 걸러 쓴다.
    private(set) var sortedBase: [TrackRow] = []
    private var suppressRefresh = false
    /// 읽기 순서(유스케이스): 처음 열기·바뀜 확인·사본 뜨기 요청 합치기·Music 최신화·동기화 창 목록. 화면은 `readScreen`으로 붙인다
    @ObservationIgnored let readFlow: LibraryReadFlow
    /// 읽기 세대·요청 순번(`readFlow`가 세어 알린다). 늦게 끝난 읽기·Music 최신화·파일 확인·USB 사본 출처를 이것으로 가른다.
    /// 뷰가 쓰기 판정 단추(`usbSyncSourceIsCurrent`)에서 읽으므로 관찰하는 값으로 둔다.
    private(set) var reads = LibraryReadSequence()
    /// 결과 채택 전에도 조용한 다시 읽기 시작을 native USB 작업에서 구분한다.
    var snapshotReadEpoch: Int { reads.generation }
    /// 읽은 목록의 사본 지문과 그 읽기 세대(USB 작업 사본의 출처, `Usb/LibraryStore+UsbSnapshot`)
    @ObservationIgnored private(set) var usbSnapshotStamp: UsbSyncSnapshotProvenance?
    @ObservationIgnored private(set) var usbSnapshotEpoch: Int?

    /// 마지막 라이브러리 오류. 읽기·쓰기 흐름이 이 상태를 본다. 화면에는 알릴 때 창 알림으로 띄운다(목록 위 오류 줄은 없앴다, #307)
    private(set) var lastError: String?
    /// 오류 상태를 알린 창 알림. 오류가 풀리면 아직 떠 있는 그 알림을 거둔다
    @ObservationIgnored private var lastErrorToast: AppToast.ID?
    /// 상태 안내마다 마지막으로 알린 내용(`notifyState`)
    @ObservationIgnored private var stateNotices: [StateNotice: String] = [:]
    /// 반영 세션이 뒤따른 경고(`.followUp`)를 알렸다. 세션은 바로 뒤 같은 경고를 오류 상태로도 남긴다(`.libraryError`, 쓰기 결과 알림이 이미 담는다)
    @ObservationIgnored var followUpAwaitingError = false
    private(set) var lastReadFailure: LibraryReadFailure?
    var unreadableDraftKinds: [String: Set<WritePart>] = [:]

    // 태그 시트 되돌리기(`TagEditStore`). 편집이 반영될 때마다 tagRevision이 올라 시트가 보이는 줄을 다시 그린다.
    var canFillDownTags = false
    var tagRevision = 0

    // MARK: - 상태 바꾸기
    // 읽은 곡·목록 줄·초안 표시·오류는 이 파일에서만 바꾼다(읽기 순번은 `readFlow`가 바꾼다). 확장(+Loading·+List·+DraftIndex …)도 아래 메서드로 고쳐,
    // 저장소를 받는 다른 코드(USB 화면 등)가 쓰기 판정의 근거(`snapshotURL`·`previewRevision` …)를 실수로 바꾸지 못하게 한다.

    func invalidatePendingLoads() { readFlow.invalidate() }
    /// 읽기 순번이 바뀌었다(`readFlow`가 알린다)
    func setReads(_ sequence: LibraryReadSequence) { reads = sequence }

    /// 읽은 곡 행을 넣는다. 지난 확인에서 없던 파일은 새 확인이 끝날 때까지 '파일 없음'으로 둔다.
    /// 초안 파일 시각도 잊어 다음 바깥 확인이 다시 읽게 한다.
    func applyLoadedRows(from loaded: LoadedLibrary) {
        let loadedRows = loaded.rows.map { row in
            var row = row
            row.fileMissing = missingPathCache.contains(row.track.folderPath)
            return row
        }
        rows = loadedRows
        rowsByID = Dictionary(loadedRows.map { ($0.id, $0) }, uniquingKeysWith: { first, _ in first })
        rowsByUUID = Dictionary(loadedRows.map { ($0.track.uuid, $0) }, uniquingKeysWith: { first, _ in first })
        report = loaded.report
        filterCounts = loaded.filterCounts
        filterCounts[.missingFile] = rows.lazy.filter(LibraryFilter.missingFile.includes).count
        // 읽는 동안(백그라운드) 숨기기 설정을 알 수 없었으니, 숨기는 중이면 곡 수를 다시 센다.
        if hideStreaming { recountFilters() }
        duplicateGroups = loaded.duplicateGroups
        draftFileStamps = nil
    }

    /// 읽은 사본을 이 목록의 출처로 정한다. USB 작업 사본의 출처(`usb`)는 이 읽기 세대의 것이다.
    func adoptSnapshot(_ snapshot: URL, usb: UsbSyncSnapshotProvenance?, generation: Int) {
        snapshotURL = snapshot
        usbSnapshotStamp = usb
        usbSnapshotEpoch = generation
        onSnapshotLoaded?(snapshot)
        previewRevision += 1
    }

    /// 읽기가 끝났다(쓰기 뒤 다시 읽기가 실제로 끝났는지 `completedLoadCount`로 본다)
    func markLoadSucceeded() {
        phase = .loaded
        lastReadFailure = nil
        completedLoadCount += 1
    }

    /// 읽기 실패: 이미 라이브러리가 있으면 그대로 두고 알림으로, 없으면 실패 화면으로 알린다.
    /// 알림은 초안 저장 오류와 같은 자리이므로 무엇이 실패했는지 문구 앞에 적는다.
    func reportReadFailure(_ failure: LibraryReadFailure) {
        lastReadFailure = failure
        if failure.keepsPreviousLibrary {
            phase = .loaded
            reportLibraryError(failure.message)
        } else {
            phase = .failed(failure.message)
        }
    }

    /// 원인 분류 없이 실패 화면으로 간다(사본을 뜨지 않은 이유 등). 이전 실패의 원인을 끌고 오지 않는다.
    func showUnclassifiedFailure(_ message: String) {
        lastReadFailure = nil
        phase = .failed(message)
    }

    /// 라이브러리 오류를 오류 상태에 두고 창 알림으로 알린다(활동 기록에 남는다). 초안을 잃을 수 있는 저장 실패는 `.failure`로 닫을 때까지 남긴다.
    func reportLibraryError(_ message: String, kind: AppToast.Kind = .warning) {
        let showing = lastErrorToast != nil && toast?.id == lastErrorToast
        // 같은 오류의 알림이 아직 떠 있으면 다시 띄우지 않는다. 읽을 때마다 같은 실패가 쌓이고 떠 있는 실패 알림을 놓치지 않게(#307).
        // 닫았거나 띄우지 못했으면 다시 알린다(다시 일어난 오류다, #230)
        if showing, lastError == message { return }
        lastError = message
        // 앞 오류의 알림이 아직 떠 있으면 새 오류로 바꾼다(닫을 때까지 남는 실패가 새 오류를 막지 않게)
        if showing, let lastErrorToast { dismissToast(lastErrorToast) }
        lastErrorToast = notify(.notice(text: message, kind: kind))
    }
    /// 다른 알림이 이미 담은 오류: 상태만 남긴다
    func setLibraryErrorQuietly(_ message: String) { lastError = message }
    func clearLibraryError() {
        lastError = nil
        // 풀린 오류를 계속 보이지 않는다. 닫을 때까지 남는 실패는 그동안 다른 안내도 막는다
        if let lastErrorToast { dismissToast(lastErrorToast) }
        lastErrorToast = nil
    }

    func whileSynchronizingLibrary(_ body: () async -> Void) async {
        isSynchronizingLibrary = true
        defer { isSynchronizingLibrary = false }
        await body()
    }

    /// CDJ가 덱의 곡을 실었다: 덱 곡 ID와 함께 내린다. rekordbox에 쓰는 동안이면 끝난 뒤에 내린다(#278)
    func unloadDeckForCDJ() {
        guard !libraryBusy else {
            unloadsDeckAfterWrite = true
            return
        }
        unloadsDeckAfterWrite = false
        setDeckTrack(nil)
    }

    /// 덱의 곡을 정하고 덱에 알린다(nil이면 내리기)
    func setDeckTrack(_ row: TrackRow?) {
        deckTrackID = row?.track.id
        onLoadToDeck?(row)
    }

    /// 덱의 곡이 다른 ID로 바뀌었다(추가한 곡을 rekordbox에 넣음). 다음 `refreshDeckTrack`에서 새 곡으로 올린다.
    func moveDeckTrack(to id: String) { deckTrackID = id }

    // 목록 줄(`LibraryStore+List`)

    /// 숨기기까지 적용한 줄을 정렬해 둔다(검색 전 순서).
    /// 큰 `TrackRow` 구조체 자체를 스왑·반복 프로퍼티 계산하지 않고, 인덱스+키 투영으로 정렬해 목록 전환·정렬 비용을 크게 줄인다.
    func applyListBase(_ visible: TrackListProjection.Visible) {
        if streamingHiddenInView != visible.hiddenCount { streamingHiddenInView = visible.hiddenCount }
        hiddenStreamingRowIDs = visible.hiddenIDs
        hiddenStreamingRows = visible.hiddenRows
        sortedBase = Self.sortRows(visible.rows, using: sortOrder)
    }

    private static func sortRows(_ rows: [TrackRow], using sortOrder: [KeyPathComparator<TrackRow>]) -> [TrackRow] {
        guard !sortOrder.isEmpty, rows.count > 1 else { return rows }
        // 단일 정렬(앱의 모든 열 클릭·기본 정렬)은 키를 한 번만 뽑아 (키, 인덱스)를 정렬한 뒤 행을 한 번 재배치한다.
        if sortOrder.count == 1, let first = sortOrder.first {
            let asc = first.order == .forward
            func permute<K: Comparable>(_ key: (TrackRow) -> K) -> [TrackRow] {
                var pairs = rows.enumerated().map { (idx: $0.offset, key: key($0.element)) }
                pairs.sort { a, b in
                    if a.key == b.key { return a.idx < b.idx }
                    return asc ? (a.key < b.key) : (a.key > b.key)
                }
                return pairs.map { rows[$0.idx] }
            }
            func permuteLocalized(_ key: (TrackRow) -> String) -> [TrackRow] {
                var pairs = rows.enumerated().map { (idx: $0.offset, key: key($0.element)) }
                pairs.sort { a, b in
                    let cmp = a.key.localizedStandardCompare(b.key)
                    if cmp == .orderedSame { return a.idx < b.idx }
                    return asc ? (cmp == .orderedAscending) : (cmp == .orderedDescending)
                }
                return pairs.map { rows[$0.idx] }
            }
            switch first.keyPath {
            // ISO 날짜(YYYY-MM-DD)는 UTF-8 사전순이 ICU localizedStandardCompare와 같다.
            case \TrackRow.importedOn: return permute(\.importedOn)
            // 형식 이름에는 지역화한 글(스트림)이 섞여 지역 정렬을 따른다
            case \TrackRow.formatName: return permuteLocalized(\.formatName)
            case \TrackRow.bpmValue: return permute(\.bpmValue)
            case \TrackRow.releaseYear: return permute(\.releaseYear)
            case \TrackRow.trackNumber: return permute(\.trackNumber)
            case \TrackRow.ratingValue: return permute(\.ratingValue)
            case \TrackRow.colorSortKey: return permute(\.colorSortKey)
            case \TrackRow.lengthSeconds: return permute(\.lengthSeconds)
            case \TrackRow.tempoChangeCount: return permute(\.tempoChangeCount)
            case \TrackRow.playCount: return permute(\.playCount)
            case \TrackRow.hotCueCount: return permute(\.hotCueCount)
            case \TrackRow.memoryCueCount: return permute(\.memoryCueCount)
            case \TrackRow.title: return permuteLocalized(\.title)
            case \TrackRow.artist: return permuteLocalized(\.artist)
            case \TrackRow.genre: return permuteLocalized(\.genre)
            case \TrackRow.album: return permuteLocalized(\.album)
            case \TrackRow.albumArtist: return permuteLocalized(\.albumArtist)
            case \TrackRow.composer: return permuteLocalized(\.composer)
            case \TrackRow.comment: return permuteLocalized(\.comment)
            case \TrackRow.commentClassName: return permuteLocalized(\.commentClassName)
            case \TrackRow.keyName: return permuteLocalized(\.keyName)
            case \TrackRow.usbSyncText: return permuteLocalized(\.usbSyncText)
            default: break
            }
        }
        return rows.sorted(using: sortOrder)
    }

    /// 목록이 검색·필터 때문에 비었으면 숨긴 스트리밍 줄 가운데 같은 검색·필터에 맞는 줄을 센다(#348).
    /// 판정은 곡 목록과 같은 함수(`TrackListProjection.filtered`)다. 보이는 줄이 있거나 검색·필터가 없으면 세지 않는다(입력마다 부르는 곳이라 비었을 때만 센다).
    func recountHiddenStreamingMatches() {
        let conditioned = !TrackSearch.Query(search).isEmpty || isAttributeFiltered
        let matching = displayRows.isEmpty && conditioned && !hiddenStreamingRows.isEmpty
            ? TrackListProjection.filtered(hiddenStreamingRows, search: search, filter: filter, draftEdits: searchedDraftEdits).count : 0
        if streamingHiddenMatching != matching { streamingHiddenMatching = matching }
    }

    /// 표에 보일 줄(검색·거르기 뒤)과 중복 후보 묶음
    func showRows(_ rows: [TrackRow], duplicateGroups: [LibraryRecords.DuplicateGroup] = []) {
        displayDuplicateGroups = duplicateGroups
        displayRows = rows
    }

    /// 정렬을 고치는 동안은 목록을 다시 만들지 않는다
    func withoutListRefresh(_ change: () -> Void) {
        suppressRefresh = true
        change()
        suppressRefresh = false
    }

    /// 필터별 곡 수. 숨기는 곡은 세지 않는다.
    func recountFilters() {
        let filters = LibraryFilter.visible(commentPreset: commentPreset, hidingStreaming: hideStreaming)
        filterCounts = StreamingVisibility.filterCounts(rows, filters: filters, hidingStreaming: hideStreaming,
                                                        track: { $0.track }, includes: { $0.includes($1) })
    }

    /// 코멘트 규칙을 곡 행·추가한 곡 행·보고서에 다시 적용한다
    func applyCommentRuleToRows(_ rule: (any CommentRule)?) {
        for index in rows.indices { rows[index].applyCommentRule(rule) }
        for index in staging.stagedRows.indices { staging.stagedRows[index].applyCommentRule(rule) }
        for row in rows + staging.stagedRows { rowsByID[row.id] = row; rowsByUUID[row.track.uuid] = row }
        report?.applyCommentRule(rule, comments: rows.map(\.comment))
    }

    /// 곡 행 하나를 같은 UUID의 새 값으로 바꾼다
    func replaceRow(_ row: TrackRow) {
        rows = rows.map { $0.track.uuid == row.track.uuid ? row : $0 }
        rowsByUUID[row.track.uuid] = row
        rowsByID[row.track.id] = row
    }

    /// 음원 파일이 있는지 뒤에서 확인해 행·'파일 없음' 개수에 반영한다(#126). 읽은 뒤·디스크를 연결하거나 뺄 때·머리 줄 `…` 메뉴의 다시 확인 항목에서 부른다.
    /// 확인 결과는 곡 행·배지·필터 수를 바꾸므로 화면 모델이 아니라 핵심이 한다. 큰 라이브러리의 확인(곡마다 파일 시스템 조회)이 메인 스레드를 막지 않게 한다.
    func checkMissingFiles() {
        missingFileTask?.cancel()
        let generation = reads.generation
        let tracks = rows.map(\.track), useCases = useCases
        isCheckingFiles = true
        missingFileTask = Task { [weak self] in
            let result = await useCases.missingFiles(tracks)
            guard let self, !Task.isCancelled else { return }
            // 그사이 다시 읽기 시작했으면 버린다(새로 읽은 뒤 다시 확인한다).
            guard reads.isCurrent(generation) else {
                isCheckingFiles = false
                return
            }
            applyMissingFiles(result)
        }
    }

    /// 파일 확인 결과를 행·'파일 없음' 개수에 넣는다(#126)
    private func applyMissingFiles(_ result: MissingFiles) {
        isCheckingFiles = false
        missingFiles = result
        // 사본을 고쳐 한 번에 넣는다(곡마다 고치면 관찰 알림이 곡 수만큼 나간다).
        var updated = rows, byID = rowsByID, byUUID = rowsByUUID
        var changed = false
        for index in updated.indices {
            let missing = result.trackIDs.contains(updated[index].track.id)
            guard updated[index].fileMissing != missing else { continue }
            updated[index].fileMissing = missing
            byID[updated[index].id] = updated[index]
            byUUID[updated[index].track.uuid] = updated[index]
            changed = true
        }
        missingPathCache = Set(updated.lazy.filter(\.fileMissing).map(\.track.folderPath))
        filterCounts[.missingFile] = updated.lazy.filter(LibraryFilter.missingFile.includes).count
        guard changed else { return }
        rows = updated
        rowsByID = byID
        rowsByUUID = byUUID
        refreshBase()
    }

    // 초안 표시(`LibraryStore+DraftIndex`)

    /// 저장을 맡긴 태그 초안 곡을 기억한다(저장 실패를 이 저장소 것만 본다). 유스케이스·반영 세션이 저장한 초안도 여기에 센다
    func rememberTagSaves(_ tags: [TagDraft]) { tagSaveAttempts.formUnion(tags.map(\.trackUUID)) }

    func rememberDraftFileStamps(_ stamps: [String: Date]?) { draftFileStamps = stamps }

    /// 큐·그리드·게인 초안이 있는 곡. nil인 종류는 그대로 둔다.
    func setDraftMarks(cue: Set<String>? = nil, grid: Set<String>? = nil, gain: Set<String>? = nil) {
        if let cue { cueDraftUUIDs = cue }
        if let grid { gridDraftUUIDs = grid }
        if let gain { gainDraftUUIDs = gain }
    }

    func setDraftMark(_ kind: DeckModel.DraftKind, trackUUID: String, exists: Bool) {
        switch kind {
        case .cue: if exists { cueDraftUUIDs.insert(trackUUID) } else { cueDraftUUIDs.remove(trackUUID) }
        case .grid: if exists { gridDraftUUIDs.insert(trackUUID) } else { gridDraftUUIDs.remove(trackUUID) }
        case .gain: if exists { gainDraftUUIDs.insert(trackUUID) } else { gainDraftUUIDs.remove(trackUUID) }
        }
    }

    /// 초안이 하나라도 있는 곡을 모두 다시 센다
    func recountEdited() {
        editedUUIDs = cueDraftUUIDs.union(gridDraftUUIDs).union(gainDraftUUIDs).union(tagDrafts.keys).union(artworkDrafts.keys)
    }

    func updateEdited(_ uuid: String) {
        let edited = cueDraftUUIDs.contains(uuid) || gridDraftUUIDs.contains(uuid) || gainDraftUUIDs.contains(uuid) || tagDrafts[uuid] != nil
            || artworkDrafts[uuid] != nil
        // 바뀔 때만 건드려서 표의 ✎ 칸이 불필요하게 다시 그려지지 않게 한다.
        if edited, !editedUUIDs.contains(uuid) { editedUUIDs.insert(uuid) }
        if !edited, editedUUIDs.contains(uuid) { editedUUIDs.remove(uuid) }
    }

    /// 여러 곡의 초안 표시를 한 번에 갱신한다(600곡 일괄 편집에서 `@Observable` 알림을 1번으로 합친다).
    func updateEdited<S: Sequence>(contentsOf uuids: S) where S.Element == String {
        var next = editedUUIDs
        var changed = false
        for uuid in uuids {
            let edited = cueDraftUUIDs.contains(uuid) || gridDraftUUIDs.contains(uuid) || gainDraftUUIDs.contains(uuid)
                || tagDrafts[uuid] != nil || artworkDrafts[uuid] != nil
            if edited {
                if next.insert(uuid).inserted { changed = true }
            } else {
                if next.remove(uuid) != nil { changed = true }
            }
        }
        if changed { editedUUIDs = next }
    }
}
