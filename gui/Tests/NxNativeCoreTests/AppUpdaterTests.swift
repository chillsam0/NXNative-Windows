import CryptoKit
import Foundation
import XCTest
@testable import NxNativeCore

final class AppUpdaterTests: XCTestCase {
    func testMakeReleasesRequestDisablesLocalCache() {
        let req = AppUpdater.makeReleasesRequest()
        XCTAssertEqual(req.url, AppUpdater.defaultReleasesURL)
        XCTAssertEqual(req.cachePolicy, .reloadIgnoringLocalCacheData)
        XCTAssertEqual(req.value(forHTTPHeaderField: "Accept"), "application/vnd.github+json")
        XCTAssertEqual(req.value(forHTTPHeaderField: "User-Agent"), "NxNativeGUI")
    }

    func testParseBuildNumber() {
        XCTAssertEqual(AppUpdater.parseBuildNumber(from: "202612071002"), 202612071002)
        XCTAssertEqual(AppUpdater.parseBuildNumber(from: "1.0.202612071002"), 202612071002)
        XCTAssertEqual(AppUpdater.parseBuildNumber(from: "gui-v1.0.202612071002"), 202612071002)
        XCTAssertNil(AppUpdater.parseBuildNumber(from: ""))
        XCTAssertNil(AppUpdater.parseBuildNumber(from: "dev"))
        XCTAssertNil(AppUpdater.parseBuildNumber(from: "v1.0"))
    }

    func testExtractSHA256FromDigestAndReleaseBody() {
        let shaA = String(repeating: "a", count: 64)
        let shaB = String(repeating: "b", count: 64)
        XCTAssertEqual(AppUpdater.extractSHA256(digest: "sha256:\(shaA.uppercased())", body: "- **SHA-256:** `\(shaB)`"), shaA)
        XCTAssertEqual(AppUpdater.extractSHA256(digest: nil, body: "- **SHA-256:** `\(shaB)`\n"), shaB)
        XCTAssertNil(AppUpdater.extractSHA256(digest: "sha256:short", body: "no checksum here"))
    }

    func testSelectLatestReleaseFiltersAndComparesBuildNumbers() throws {
        let sha = String(repeating: "c", count: 64)
        let releases: [[String: Any]] = [
            [
                "tag_name": "gui-v1.0.202612071000",
                "draft": false,
                "prerelease": false,
                "html_url": "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071000",
                "body": "Older release",
                "assets": [
                    ["name": "NxNative-1.0.202612071000.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071000/NxNative-1.0.202612071000.dmg", "size": 1000]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071010",
                "draft": true,
                "prerelease": false,
                "assets": [
                    ["name": "NxNative-1.0.202612071010.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/draft/x.dmg"]
                ]
            ],
            [
                "tag_name": "other-v9.9.999999999999",
                "draft": false,
                "prerelease": false,
                "assets": [
                    ["name": "other.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/other/other.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071005",
                "draft": false,
                "prerelease": false,
                "html_url": "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071005",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "NxNative-1.0.202612071005.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071005/NxNative-1.0.202612071005.dmg", "size": 2048]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071009",
                "draft": false,
                "prerelease": false,
                "assets": [
                    ["name": "insecure.dmg", "browser_download_url": "http://example.com/insecure.dmg"]
                ]
            ]
        ]
        let data = try JSONSerialization.data(withJSONObject: releases)

        let older = try AppUpdater.selectLatestRelease(from: data, currentBuildNumber: 202612071002)
        XCTAssertTrue(older.isNewer)
        XCTAssertEqual(older.latest?.version, "1.0.202612071005")
        XCTAssertEqual(older.latest?.buildNumber, 202612071005)
        XCTAssertEqual(older.latest?.expectedSHA256, sha)
        XCTAssertEqual(older.latest?.sizeBytes, 2048)

        let same = try AppUpdater.selectLatestRelease(from: data, currentBuildNumber: 202612071005)
        XCTAssertFalse(same.isNewer)
        XCTAssertEqual(same.latest?.buildNumber, 202612071005)

        let ahead = try AppUpdater.selectLatestRelease(from: data, currentBuildNumber: 202612071006)
        XCTAssertFalse(ahead.isNewer)

        let dev = try AppUpdater.selectLatestRelease(from: data, currentBuildNumber: nil)
        XCTAssertTrue(dev.isNewer)
    }

    func testSHA256HexMatchesKnownDigest() throws {
        let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("nxupdater-sha-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: tmp) }
        try Data("hello nxnative".utf8).write(to: tmp)
        // echo -n "hello nxnative" | shasum -a 256
        let digest = try AppUpdater.sha256Hex(ofFileAt: tmp)
        XCTAssertEqual(digest, "1d0122e62e04596a095d2ce961f40d1f5ad2507c6eb6a1757683d8dfdd6afc84")
    }

    func testParseMountPointFromHdiutilPlist() throws {
        let plistObj: [String: Any] = [
            "system-entities": [
                ["dev-entry": "/dev/disk9"],
                ["dev-entry": "/dev/disk9s1", "mount-point": "/Volumes/nxnative 1.0.202612071005"]
            ]
        ]
        let data = try PropertyListSerialization.data(fromPropertyList: plistObj, format: .xml, options: 0)
        XCTAssertEqual(AppUpdater.parseMountPoint(fromHdiutilPlist: data)?.path, "/Volumes/nxnative 1.0.202612071005")
        XCTAssertNil(AppUpdater.parseMountPoint(fromHdiutilPlist: Data("not a plist".utf8)))
    }

    func testValidateAppBundleAndCanReplaceInPlace() throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("nxupdater-app-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }

        let app = root.appendingPathComponent("NxNative.app", isDirectory: true)
        let macOS = app.appendingPathComponent("Contents/MacOS", isDirectory: true)
        let resources = app.appendingPathComponent("Contents/Resources", isDirectory: true)
        try fm.createDirectory(at: macOS, withIntermediateDirectories: true)
        try fm.createDirectory(at: resources, withIntermediateDirectories: true)
        let exec = macOS.appendingPathComponent("NxNative")
        let trueBinary = URL(fileURLWithPath: "/usr/bin/true")
        if fm.isExecutableFile(atPath: trueBinary.path) {
            try fm.copyItem(at: trueBinary, to: exec)
        } else {
            try Data("#!/bin/sh\n".utf8).write(to: exec)
        }
        try fm.setAttributes([.posixPermissions: 0o755], ofItemAtPath: exec.path)

        let plist: [String: Any] = [
            "CFBundleIdentifier": AppUpdater.expectedBundleID,
            "CFBundleExecutable": "NxNative",
            "CFBundleVersion": "202612071005",
            "CFBundleShortVersionString": "1.0.202612071005"
        ]
        let plistData = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
        try plistData.write(to: app.appendingPathComponent("Contents/Info.plist"))

        // Unsigned bundle must fail code signature verification
        XCTAssertThrowsError(try AppUpdater.validateAppBundle(at: app, expectedBuildNumber: 202612071005))

        // Ad-hoc sign the bundle just like gui/build_app.sh does
        let sign = Process()
        sign.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
        sign.arguments = ["--force", "--deep", "--sign", "-", app.path]
        try sign.run()
        sign.waitUntilExit()
        XCTAssertEqual(sign.terminationStatus, 0, "codesign should ad-hoc sign the test app bundle")

        XCTAssertNoThrow(try AppUpdater.validateAppBundle(at: app, expectedBuildNumber: 202612071005))
        XCTAssertThrowsError(try AppUpdater.validateAppBundle(at: app, expectedBuildNumber: 202612071006))
        XCTAssertTrue(AppUpdater.canReplaceInPlace(appURL: app).ok)

        // Tampering with a signed bundle must fail validation
        let tamperedFile = resources.appendingPathComponent("tampered.txt")
        try Data("tampered".utf8).write(to: tamperedFile)
        XCTAssertThrowsError(try AppUpdater.validateAppBundle(at: app, expectedBuildNumber: 202612071005))
        try fm.removeItem(at: tamperedFile)
        XCTAssertNoThrow(try AppUpdater.validateAppBundle(at: app, expectedBuildNumber: 202612071005))

        // Non-.app path (e.g. swift run binary) cannot be replaced in place
        XCTAssertFalse(AppUpdater.canReplaceInPlace(appURL: exec).ok)

        // App Translocation path cannot be replaced in place
        let translocated = URL(fileURLWithPath: "/private/var/folders/xx/AppTranslocation/1234/d/NxNative.app")
        XCTAssertFalse(AppUpdater.canReplaceInPlace(appURL: translocated).ok)

        // Wrong bundle ID fails validation
        let wrongPlist: [String: Any] = [
            "CFBundleIdentifier": "com.example.other",
            "CFBundleExecutable": "NxNative",
            "CFBundleVersion": "202612071005"
        ]
        let wrongData = try PropertyListSerialization.data(fromPropertyList: wrongPlist, format: .xml, options: 0)
        try wrongData.write(to: app.appendingPathComponent("Contents/Info.plist"))
        XCTAssertThrowsError(try AppUpdater.validateAppBundle(at: app))
        XCTAssertFalse(AppUpdater.canReplaceInPlace(appURL: app).ok)
    }

    func testSelectLatestReleaseRejectsUntrustedHostsInvalidHTMLURLMissingSHAAndBadAssetNames() throws {
        let sha = String(repeating: "d", count: 64)
        let releases: [[String: Any]] = [
            [
                "tag_name": "gui-v1.0.202612071030",
                "draft": false,
                "prerelease": false,
                "html_url": "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071030",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "NxNative-1.0.202612071030.dmg", "browser_download_url": "https://evil.example/NxNative-1.0.202612071030.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071029",
                "draft": false,
                "prerelease": false,
                "html_url": "http://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071029",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "NxNative-1.0.202612071029.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071029/NxNative.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071028",
                "draft": false,
                "prerelease": false,
                "html_url": "javascript:alert(1)",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "NxNative-1.0.202612071028.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071028/NxNative.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071027",
                "draft": false,
                "prerelease": false,
                "html_url": "https://evil.example/release",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "NxNative-1.0.202612071027.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071027/NxNative.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071026",
                "draft": false,
                "prerelease": false,
                "html_url": "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071026",
                "body": "Release without a checksum",
                "assets": [
                    ["name": "NxNative-1.0.202612071026.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071026/NxNative.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071025",
                "draft": false,
                "prerelease": false,
                "html_url": "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071025",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "../escape.dmg", "browser_download_url": "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071025/escape.dmg"]
                ]
            ],
            [
                "tag_name": "gui-v1.0.202612071020",
                "draft": false,
                "prerelease": false,
                "html_url": "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071020",
                "body": "- **SHA-256:** `\(sha)`",
                "assets": [
                    ["name": "NxNative-1.0.202612071020.dmg", "browser_download_url": "https://release-assets.githubusercontent.com/github-production-release-asset/123/NxNative.dmg"]
                ]
            ]
        ]
        let data = try JSONSerialization.data(withJSONObject: releases)
        let result = try AppUpdater.selectLatestRelease(from: data, currentBuildNumber: 202612071000)
        XCTAssertTrue(result.isNewer)
        XCTAssertEqual(result.latest?.buildNumber, 202612071020)
        XCTAssertEqual(result.latest?.expectedSHA256, sha)
    }

    func testDownloadAndVerifyDMGRejectsUntrustedHostMissingSHAAndPathTraversal() async throws {
        let sha = String(repeating: "e", count: 64)
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("nxupdater-dl-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let validHTML = URL(string: "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071005")!
        let trustedURL = URL(string: "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071005/NxNative.dmg")!

        let invalidReleases: [AppReleaseInfo] = [
            // Untrusted HTTPS host
            AppReleaseInfo(
                tagName: "gui-v1.0.202612071005",
                version: "1.0.202612071005",
                buildNumber: 202612071005,
                assetName: "NxNative-1.0.202612071005.dmg",
                downloadURL: URL(string: "https://evil.example/NxNative.dmg")!,
                htmlURL: validHTML,
                expectedSHA256: sha
            ),
            // Non-HTTPS on trusted host
            AppReleaseInfo(
                tagName: "gui-v1.0.202612071005",
                version: "1.0.202612071005",
                buildNumber: 202612071005,
                assetName: "NxNative-1.0.202612071005.dmg",
                downloadURL: URL(string: "http://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071005/NxNative.dmg")!,
                htmlURL: validHTML,
                expectedSHA256: sha
            ),
            // Missing SHA-256
            AppReleaseInfo(
                tagName: "gui-v1.0.202612071005",
                version: "1.0.202612071005",
                buildNumber: 202612071005,
                assetName: "NxNative-1.0.202612071005.dmg",
                downloadURL: trustedURL,
                htmlURL: validHTML,
                expectedSHA256: nil
            ),
            // Malformed SHA-256
            AppReleaseInfo(
                tagName: "gui-v1.0.202612071005",
                version: "1.0.202612071005",
                buildNumber: 202612071005,
                assetName: "NxNative-1.0.202612071005.dmg",
                downloadURL: trustedURL,
                htmlURL: validHTML,
                expectedSHA256: "not-a-valid-sha"
            ),
            // Path traversal assetName
            AppReleaseInfo(
                tagName: "gui-v1.0.202612071005",
                version: "1.0.202612071005",
                buildNumber: 202612071005,
                assetName: "../escape.dmg",
                downloadURL: trustedURL,
                htmlURL: validHTML,
                expectedSHA256: sha
            ),
            // Nested path separator assetName
            AppReleaseInfo(
                tagName: "gui-v1.0.202612071005",
                version: "1.0.202612071005",
                buildNumber: 202612071005,
                assetName: "nested/NxNative.dmg",
                downloadURL: trustedURL,
                htmlURL: validHTML,
                expectedSHA256: sha
            )
        ]

        for release in invalidReleases {
            do {
                _ = try await AppUpdater.downloadAndVerifyDMG(release: release, destinationDirectory: tempDir) { _, _, _ in }
                XCTFail("Expected downloadAndVerifyDMG to reject invalid release: \(release)")
            } catch let error as AppUpdateError {
                guard case .invalidResponse = error else {
                    XCTFail("Expected .invalidResponse, got \(error)")
                    continue
                }
            }
        }

        // Safe destination path uses fixed build-number filename inside destinationDirectory
        let validRelease = AppReleaseInfo(
            tagName: "gui-v1.0.202612071005",
            version: "1.0.202612071005",
            buildNumber: 202612071005,
            assetName: "NxNative-1.0.202612071005.dmg",
            downloadURL: trustedURL,
            htmlURL: validHTML,
            expectedSHA256: sha
        )
        let dest = try AppUpdater.safeDownloadDestinationURL(for: validRelease, in: tempDir)
        XCTAssertEqual(dest.lastPathComponent, "NxNative-202612071005.dmg")
        XCTAssertEqual(dest.deletingLastPathComponent(), tempDir.standardizedFileURL)
    }

    func testRedirectValidationAllowsTrustedHostsAndRejectsUntrustedTargets() {
        let allowed = [
            "https://github.com/seedds/nxnative/releases/download/gui-v1.0.1/NxNative.dmg",
            "https://objects.githubusercontent.com/github-production-release-asset-2e65be/123/asset",
            "https://release-assets.githubusercontent.com/github-production-release-asset/123/asset"
        ]
        for urlStr in allowed {
            let req = URLRequest(url: URL(string: urlStr)!)
            if case .failure(let error) = DMGDownloader.validateRedirectRequest(req) {
                XCTFail("Expected redirect to \(urlStr) to be allowed, got \(error)")
            }
        }

        let blocked = [
            "http://objects.githubusercontent.com/asset",
            "https://evil.example/NxNative.dmg",
            "https://github.com.evil.example/NxNative.dmg",
            "file:///tmp/NxNative.dmg",
            "https://user:pass@github.com/NxNative.dmg"
        ]
        for urlStr in blocked {
            let req = URLRequest(url: URL(string: urlStr)!)
            if case .success = DMGDownloader.validateRedirectRequest(req) {
                XCTFail("Expected redirect to \(urlStr) to be blocked")
            }
        }
    }

    func testDetachedEd25519SignatureVerification() async throws {
        let sha = String(repeating: "f", count: 64)
        let privateKey = Curve25519.Signing.PrivateKey()
        let publicKeyB64 = privateKey.publicKey.rawRepresentation.base64EncodedString()
        let otherPublicKeyB64 = Curve25519.Signing.PrivateKey().publicKey.rawRepresentation.base64EncodedString()

        let signature = try privateKey.signature(for: Data("nxnative-dmg-sha256:\(sha)".utf8))
        let sigB64 = signature.base64EncodedString()

        let body = """
        - **SHA-256:** `\(sha)`
        - **Ed25519-Signature:** `\(sigB64)`
        """
        XCTAssertEqual(AppUpdater.extractEd25519Signature(body: body), sigB64)
        XCTAssertNil(AppUpdater.extractEd25519Signature(body: "no signature here"))

        XCTAssertNoThrow(
            try AppUpdater.verifyDetachedSignature(
                sha256Hex: sha,
                signatureBase64: sigB64,
                publicKeyBase64: publicKeyB64
            )
        )

        // Missing signature fails closed
        XCTAssertThrowsError(
            try AppUpdater.verifyDetachedSignature(
                sha256Hex: sha,
                signatureBase64: nil,
                publicKeyBase64: publicKeyB64
            )
        )

        // Wrong public key fails closed
        XCTAssertThrowsError(
            try AppUpdater.verifyDetachedSignature(
                sha256Hex: sha,
                signatureBase64: sigB64,
                publicKeyBase64: otherPublicKeyB64
            )
        )

        // Tampered digest fails closed
        let tamperedSHA = String(repeating: "0", count: 64)
        XCTAssertThrowsError(
            try AppUpdater.verifyDetachedSignature(
                sha256Hex: tamperedSHA,
                signatureBase64: sigB64,
                publicKeyBase64: publicKeyB64
            )
        )

        // downloadAndVerifyDMG fails fast when pinned key is provided and signature is missing
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("nxupdater-sig-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let unsignedRelease = AppReleaseInfo(
            tagName: "gui-v1.0.202612071005",
            version: "1.0.202612071005",
            buildNumber: 202612071005,
            assetName: "NxNative-1.0.202612071005.dmg",
            downloadURL: URL(string: "https://github.com/seedds/nxnative/releases/download/gui-v1.0.202612071005/NxNative.dmg")!,
            htmlURL: URL(string: "https://github.com/seedds/nxnative/releases/tag/gui-v1.0.202612071005")!,
            expectedSHA256: sha,
            expectedSignatureBase64: nil
        )
        do {
            _ = try await AppUpdater.downloadAndVerifyDMG(
                release: unsignedRelease,
                destinationDirectory: tempDir,
                pinnedPublicKeyBase64: publicKeyB64
            ) { _, _, _ in }
            XCTFail("Expected downloadAndVerifyDMG to reject missing Ed25519 signature when pinned key is set")
        } catch let error as AppUpdateError {
            guard case .signatureVerificationFailed = error else {
                XCTFail("Expected .signatureVerificationFailed, got \(error)")
                return
            }
        }
    }

    func testSwapHelperWaitsForProcessExitAndReplacesBundle() throws {
        let fm = FileManager.default
        let root = fm.temporaryDirectory.appendingPathComponent("nxupdater-swap-\(UUID().uuidString)", isDirectory: true)
        defer { try? fm.removeItem(at: root) }
        try fm.createDirectory(at: root, withIntermediateDirectories: true)

        let target = root.appendingPathComponent("NxNative.app", isDirectory: true)
        let staged = root.appendingPathComponent(".NxNative-update-test.app", isDirectory: true)
        try fm.createDirectory(at: target, withIntermediateDirectories: true)
        try fm.createDirectory(at: staged, withIntermediateDirectories: true)
        try Data("old".utf8).write(to: target.appendingPathComponent("marker.txt"))
        try Data("new".utf8).write(to: staged.appendingPathComponent("marker.txt"))

        let dummy = Process()
        dummy.executableURL = URL(fileURLWithPath: "/bin/sleep")
        dummy.arguments = ["0.2"]
        try dummy.run()

        try AppUpdater.launchSwapAndRelaunchHelper(
            targetAppURL: target,
            stagedAppURL: staged,
            currentPID: dummy.processIdentifier,
            relaunch: false
        )
        dummy.waitUntilExit()

        // The helper runs on its own and deletes the backup only after the new app is in place, so wait for both
        let deadline = Date().addingTimeInterval(5)
        var swapped = false
        var leftovers: [String] = []
        while Date() < deadline {
            swapped = (try? String(contentsOf: target.appendingPathComponent("marker.txt"), encoding: .utf8)) == "new"
                && !fm.fileExists(atPath: staged.path)
            leftovers = try fm.contentsOfDirectory(atPath: root.path).filter { $0.hasPrefix(".NxNative-backup-") }
            if swapped && leftovers.isEmpty { break }
            Thread.sleep(forTimeInterval: 0.05)
        }
        XCTAssertTrue(swapped, "Swap helper should atomically replace target app after PID exits")
        XCTAssertEqual(leftovers, [], "Swap helper should clean up backup bundle")
    }
}
