import Foundation
import Testing
@testable import Greenlight

@Suite struct Parsing {
    @Test func aPairingLinkGivesItsAddressAndCode() throws {
        let link = try #require(PairLink(URL(string: "greenlight://pair?url=https%3A%2F%2Fstudio.example.ts.net%3A8443&code=ABCDEFGHJK")!))
        #expect(link.url.absoluteString == "https://studio.example.ts.net:8443")
        #expect(link.code == "ABCDEFGHJK")
        #expect(PairLink(in: "Open this:\n\n  greenlight://pair?url=https%3A%2F%2Fa.ts.net&code=X\n\nIt works once.")?.code == "X")
    }

    @Test(arguments: ["greenlight://pair?code=X", "greenlight://pair?url=https%3A%2F%2Fa.ts.net", "greenlight://pair?url=http%3A%2F%2Fa.ts.net&code=X",
                      "greenlight://open?url=https%3A%2F%2Fa.ts.net&code=X", "https://pair?url=https%3A%2F%2Fa.ts.net&code=X"])
    func anyOtherLinkIsRefused(_ link: String) { #expect(PairLink(URL(string: link)!) == nil) }

    /// The token goes to this address with every request, so it is never sent in the clear.
    @Test func onlyHTTPSLeavesThisPhone() {
        #expect(HostAddress.parse(" studio.example.ts.net:8443 ")?.absoluteString == "https://studio.example.ts.net:8443")
        #expect(HostAddress.parse("https://a.ts.net/x?y#z")?.absoluteString == "https://a.ts.net")
        #expect(HostAddress.parse("http://127.0.0.1:9") != nil)
        for bad in ["http://a.ts.net", "http://127.0.0.1.evil.com", "http://localhost@example.com", "https://me@example.com", "ftp://a.ts.net", "https://", ""] {
            #expect(HostAddress.parse(bad) == nil, "\(bad)")
        }
    }

    @Test func aQuestionReadsWhatTheHostSends() throws {
        let q = try JSONDecoder().decode(Question.self, from: Data("""
            {"id":"a-1","seen":"f","kind":"asked","question":"Which?","asked":1700000000,"workspace":"fix","worktree_id":null,"goal":"","step":null,"mr":null,
             "typed_held":"On the Mac.","options":[{"label":"A","does":"","held":null},{"label":"B","does":"x","held":"On the Mac."}]}
            """.utf8))
        #expect(q.about == "fix")
        #expect(q.options.map(\.held) == [nil, "On the Mac."])
    }

    @Test func timesReadLikeTheMacApp() {
        let now = Date(timeIntervalSince1970: 1_000_000)
        #expect([5, 61, 7300, 200_000].map { ago(now.addingTimeInterval(-$0), now: now) } == ["just now", "1m ago", "2h ago", "2d ago"])
        #expect([1, 2, 12].map(Loft.count) == ["One answer needed", "Two answers needed", "12 answers needed"])
    }

    @Test @MainActor func theKeychainKeepsAndReplacesHosts() {
        let vault = Vault(account: "test-" + UUID().uuidString)
        #expect(vault.load().isEmpty)
        let a = Host(url: URL(string: "https://a.ts.net")!, name: "a", token: "1"), b = Host(url: URL(string: "https://b.ts.net")!, name: "b", token: "2")
        #expect(vault.save([a]) && vault.save([a, b]))
        #expect(vault.load() == [a, b])
        #expect(vault.save([]) && vault.load().isEmpty)
    }
}
