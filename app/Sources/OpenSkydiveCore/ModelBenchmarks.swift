import Foundation

/// The local `bench live` results used to pick a planner model.
public struct ModelBenchmarkRecommendation: Codable, Equatable, Sendable {
    public let vendor: String
    public let model: String
    public let successfulRuns: Int
    public let totalRuns: Int
    public let successRate: Double
    public let medianLatencyMs: Double?
    public let medianCostUsd: Double?

    enum CodingKeys: String, CodingKey {
        case vendor, model
        case successfulRuns = "successful_runs"
        case totalRuns = "total_runs"
        case successRate = "success_rate"
        case medianLatencyMs = "median_latency_ms"
        case medianCostUsd = "median_cost_usd"
    }

    public var appProvider: BrainLaunch.Provider? {
        BrainLaunch.providers.first { $0.vendor == vendor }
    }

    public var appProviderName: String? { appProvider?.name }

    public var resultLine: String {
        let latency = medianLatencyMs.map { String(format: "%.1f s", $0 / 1_000) } ?? "—"
        let cost = medianCostUsd.map { String(format: "$%.4f", $0) } ?? "—"
        return "\(successfulRuns)/\(totalRuns) fixture trials passed · median \(latency) · \(cost) per trial"
    }
}

/// Read-only view of local benchmark results written by `openskydive bench live`.
public enum ModelBenchmarks {
    private struct Store: Decodable {
        let version: Int
        let best: ModelBenchmarkRecommendation?
        let recommendations: [String: ModelBenchmarkRecommendation]
    }

    public static var defaultURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".openskydive/model-benchmarks.json")
    }

    public static func best(at url: URL = defaultURL) -> ModelBenchmarkRecommendation? {
        load(at: url)?.best.flatMap(valid)
    }

    public static func recommendation(for vendor: String, at url: URL = defaultURL) -> ModelBenchmarkRecommendation? {
        load(at: url)?.recommendations[vendor].flatMap(valid)
    }

    public static func defaultModel(for provider: String, at url: URL = defaultURL) -> String? {
        let vendor = BrainLaunch.provider(named: provider).vendor
        return recommendation(for: vendor, at: url)?.model
    }

    private static func load(at url: URL) -> Store? {
        guard let data = try? Data(contentsOf: url), let store = try? JSONDecoder().decode(Store.self, from: data),
              store.version == 1 else { return nil }
        return store
    }

    private static func valid(_ recommendation: ModelBenchmarkRecommendation) -> ModelBenchmarkRecommendation? {
        guard recommendation.appProvider != nil, recommendation.totalRuns >= 3,
              recommendation.successfulRuns > 0, recommendation.successRate > 0,
              !recommendation.model.isEmpty else { return nil }
        return recommendation
    }
}
