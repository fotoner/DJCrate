import SwiftUI

/// 머리 줄 자리 배치(#340). 왼쪽 묶음은 검색칸 · 필터 단추 · 켜진 필터 칩, 오른쪽 묶음은 목록 상태 · 주 단추 · `…` 메뉴 · 보기 전환이고
/// 가운데 남는 폭은 비운다. HStack은 남은 폭을 자식 수로 나눠 제안하므로 폭이 모자랄 때 무엇을 먼저 줄일지 정할 수 없다.
/// 그래서 줄이는 차례를 여기서 못 박는다(앞 단계가 안 들어갈 때만 다음 단계로 간다):
/// ① 켜진 필터 칩 → 「필터 N」 하나 ② 상태 표시 글 → 아이콘만 ③ 검색칸 240 → 160 ④ 쓰기 대기·USB 주 단추 이름의 덧붙은 말 → 툴팁으로
/// ⑤ 검색칸 160 → 120 ⑥ 필터 칩 숨김(필터 단추의 채운 아이콘이 켜짐을 알린다). ⑤⑥은 본문 최소 폭에 글자를 키운 때나 닿는 마지막 수단이다.
/// 주 단추와 `…` 메뉴, 보기 전환, 필터 단추는 줄이지 않는다. 각 자리 뷰는 제안받은 폭에 맞는 모양을 스스로 고른다(`ViewThatFits`·검색칸 폭 범위).
struct ListHeaderLayout: Layout {
    enum Role: Hashable {
        case search, filter, chips, status, primary, menu, mode
    }

    static let spacing: CGFloat = 10

    private struct RoleKey: LayoutValueKey {
        static let defaultValue: Role? = nil
    }

    static func role(_ role: Role) -> some ViewModifier { RoleModifier(role: role) }

    private struct RoleModifier: ViewModifier {
        let role: Role
        func body(content: Content) -> some View { content.layoutValue(key: RoleKey.self, value: role) }
    }

    struct Cache {
        var ladder: [(total: CGFloat, widths: [Role: CGFloat])] = []
        var idealTotal: CGFloat = 0
        var roleIndices: [Role: Int] = [:]
    }

    func makeCache(subviews: Subviews) -> Cache {
        var cache = Cache()
        updateCache(&cache, subviews: subviews)
        return cache
    }

    func updateCache(_ cache: inout Cache, subviews: Subviews) {
        var found: [Role: LayoutSubview] = [:]
        var indices: [Role: Int] = [:]
        for (i, subview) in subviews.enumerated() {
            if let role = subview[RoleKey.self] {
                found[role] = subview
                indices[role] = i
            }
        }
        let filter = width(found[.filter], nil), menu = width(found[.menu], nil), mode = width(found[.mode], nil)
        let searchWide = width(found[.search], nil), searchNarrow = width(found[.search], ListSearchField.narrowWidth)
        let searchLeast = width(found[.search], 0)
        // 칩은 (전부, 하나로 줄임, 숨김) 세 모양이다. 하나로 줄인 폭은 전부보다 1 좁게 제안해 알아낸다. 그 폭에도 안 들면(줄여도 안 좁아짐) 줄임 단계는 건너뛴다
        let chipsAll = width(found[.chips], nil)
        let chipsShrunk = chipsAll > 0 ? width(found[.chips], chipsAll - 1) : 0
        let chipsOne = chipsShrunk > 0 ? chipsShrunk : chipsAll
        let statusText = width(found[.status], nil)
        let statusIcon = found[.status] == nil ? 0 : width(found[.status], max(statusText - 1, 0))
        let primaryFull = width(found[.primary], nil), primaryShort = width(found[.primary], 0)
        func rung(search: CGFloat, chips: CGFloat, status: CGFloat, primary: CGFloat) -> (CGFloat, [Role: CGFloat]) {
            let map: [Role: CGFloat] = [.search: search, .filter: filter, .chips: chips, .status: status, .primary: primary, .menu: menu, .mode: mode]
            return (total(map), map)
        }
        cache.ladder = [
            rung(search: searchWide, chips: chipsAll, status: statusText, primary: primaryFull),
            rung(search: searchWide, chips: chipsOne, status: statusText, primary: primaryFull),
            rung(search: searchWide, chips: chipsOne, status: statusIcon, primary: primaryFull),
            rung(search: searchNarrow, chips: chipsOne, status: statusIcon, primary: primaryFull),
            rung(search: searchNarrow, chips: chipsOne, status: statusIcon, primary: primaryShort),
            rung(search: searchLeast, chips: chipsOne, status: statusIcon, primary: primaryShort),
            rung(search: searchLeast, chips: 0, status: statusIcon, primary: primaryShort),
        ]
        cache.idealTotal = cache.ladder.first?.total ?? 0
        cache.roleIndices = indices
    }

    private func width(_ view: LayoutSubview?, _ proposal: CGFloat?) -> CGFloat {
        view?.sizeThatFits(ProposedViewSize(width: proposal, height: nil)).width ?? 0
    }

    private func total(_ widths: [Role: CGFloat]) -> CGFloat {
        let present = widths.values.filter { $0 > 0 }
        return present.reduce(0, +) + CGFloat(max(present.count - 1, 0)) * Self.spacing
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout Cache) -> CGSize {
        CGSize(width: proposal.width ?? cache.idealTotal, height: proposal.height ?? ListHeaderBar.height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout Cache) {
        let chosen = (cache.ladder.first { $0.total <= bounds.width + 0.01 } ?? cache.ladder.last)?.widths ?? [:]
        func place(_ roles: [Role], from start: CGFloat) -> CGFloat {
            var x = start
            for role in roles {
                guard let idx = cache.roleIndices[role], idx < subviews.count else { continue }
                let width = chosen[role] ?? 0
                subviews[idx].place(at: CGPoint(x: x, y: bounds.midY), anchor: .leading, proposal: ProposedViewSize(width: width, height: bounds.height))
                if width > 0 { x += width + Self.spacing }
            }
            return x
        }
        let right: [Role] = [.status, .primary, .menu, .mode]
        let rightWidth = total(chosen.filter { right.contains($0.key) })
        // 가운데를 비우고 오른쪽 묶음을 오른쪽 끝에 붙인다. 모자라면(마지막 단계도 넘칠 때) 왼쪽 묶음 바로 뒤에 잇는다
        let leftEnd = place([.search, .filter, .chips], from: bounds.minX)
        _ = place(right, from: max(bounds.maxX - rightWidth, leftEnd))
    }
}
