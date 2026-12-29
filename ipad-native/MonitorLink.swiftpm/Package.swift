// swift-tools-version: 5.7

import PackageDescription
import AppleProductTypes

let package = Package(
    name: "MonitorLink",
    platforms: [
        .iOS("16.0")
    ],
    products: [
        .iOSApplication(
            name: "MonitorLink",
            targets: ["AppModule"],
            bundleIdentifier: "local.monitorlink.ipad",
            displayVersion: "1.0",
            bundleVersion: "1",
            appIcon: .placeholder(icon: .tv),
            accentColor: .presetColor(.blue),
            supportedDeviceFamilies: [.pad],
            supportedInterfaceOrientations: [.portrait, .portraitUpsideDown, .landscapeLeft, .landscapeRight],
            capabilities: [
                .localNetwork(
                    purposeString: "MonitorLink connects to your Windows PC on the local Wi-Fi network.",
                    bonjourServiceTypes: []
                ),
                .incomingNetworkConnections(),
                .appTransportSecurity(configuration: .init(allowsLocalNetworking: true)),
                .outgoingNetworkConnections()
            ]
        )
    ],
    targets: [
        .executableTarget(
            name: "AppModule",
            path: "AppModule"
        )
    ]
)
