import DJCDomain
import SwiftUI

/// 메뉴 '재생 목록'(#39·#40). 바꾼 것은 모두 초안이고 저장(⌘S) 때 rekordbox에 쓴다.
struct PlaylistCommands: View {
    let store: LibraryStore?
    /// 막힌 재생 목록 비교 시트를 여는 rekordbox 쓰기 화면 쪽
    var reflection: ReflectionCoordinator?

    private var enabled: Bool {
        guard let store, case .loaded = store.phase else { return false }
        return !store.playlists.isEditBlocked
    }

    var body: some View {
        let isEnabled = enabled
        let hasTracks = isEnabled && (store?.hasSelectedLibraryTracks == true)
        Button(.ui("새 재생 목록")) { store?.playlists.createPlaylist(isFolder: false) }
            .keyboardShortcut("n", modifiers: .command)
            .disabled(!isEnabled)
        Button(.ui("새 폴더")) { store?.playlists.createPlaylist(isFolder: true) }
            .keyboardShortcut("n", modifiers: [.command, .shift])
            .disabled(!isEnabled)
        Button(.ui("고른 곡으로 새 재생 목록")) {
            let tracks = store?.selectedRows.filter { !$0.isStaged } ?? []
            store?.playlists.createPlaylist(isFolder: false, tracks: tracks)
        }
            .keyboardShortcut("n", modifiers: [.command, .option])
            .disabled(!hasTracks)
        Divider()
        if let last = store?.playlists.lastUsedPlaylist {
            Button(.ui("‘\(last.name)’에 넣기")) { store?.playlists.addSelectionToLastPlaylist() }
                .keyboardShortcut("p", modifiers: [.command, .shift])
                .disabled(!hasTracks)
        } else {
            Button(.ui("마지막에 쓴 목록에 넣기")) {}
                .keyboardShortcut("p", modifiers: [.command, .shift])
                .disabled(true)
        }
        Button(.ui("재생 목록에 넣기…")) { store?.playlists.openPlaylistPicker() }
            .keyboardShortcut("p", modifiers: [.command, .option])
            .disabled(!hasTracks)
        Button(.ui("이 목록에서 빼기")) { store?.playlists.removeSelectedFromPlaylist() }
            .disabled(!hasTracks || store?.playlists.editablePlaylistID == nil)
        Divider()
        Button(.ui("재생 목록 편집 버리기")) { if let store { PlaylistPanels.discardAll(store: store) } }
            .disabled(!isEnabled || store?.playlists.hasPlaylistDrafts != true)
        if let store, store.playlists.blockedPlaylistEditCount > 0 {
            Button(.ui("재생 목록 현재값 가져오기…")) { reflection?.startPlaylistRecovery() }
                .disabled(!isEnabled)
        }
    }
}
